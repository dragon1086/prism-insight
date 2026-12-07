"""52-week new-high re-entry rule NH52 (KR stop exits, user decision 2026-12-07; REENTRY_V3_NH52_LIVE_MARKETS)."""
import json
import sqlite3

import pytest
import test_reentry_campaign as T
import test_reentry_v3_live as TL

from observability import reentry_v3_shadow as V3
from prism_core import reentry_campaign as C
from prism_core import reentry_v3_live as LIVE

LEVELS = {"primary_support": 110, "secondary_support": 105, "primary_resistance": 120, "secondary_resistance": 128}
ANCHOR, SIGNAL = 260, 271
NEW_HIGH = (113, 132, 112.5, 131)                           # closes over the 252-session closing high of 130
BULL = lambda day: "strong_bull"  # noqa: E731


@pytest.fixture(autouse=True)
def code_default(monkeypatch):
    """The root conftest empties the switch for the other tests; here the code default (KR) applies."""
    monkeypatch.delenv("REENTRY_V3_NH52_LIVE_MARKETS", raising=False)
    monkeypatch.delenv("REENTRY_V3_MA20R_LIVE_MARKETS", raising=False)


@pytest.fixture
def live_on(monkeypatch):
    monkeypatch.setenv("REENTRY_V3_LIVE_ENABLED", "true")
    monkeypatch.delenv("REENTRY_V3_LIVE_MARKETS", raising=False)


def _bars(after=(NEW_HIGH,)):
    rows = T._flat(100, 200) + T._rally(100, 30, 0.009)
    rows[-1] = (129, 130.5, 128.5, 130)                     # 229: the highest close of the last 252 sessions
    rows += T._flat(112, 25)
    rows.append((112, 116, 111.5, 115))                     # 255: original entry 115
    rows += [(115, 115.5, 112, 113), (113, 113.5, 110, 111), (111, 111.5, 108.5, 109), (109, 110, 108, 109)]
    rows.append((109, 109.5, 106, 107))                     # 260: stop-out (anchor), exit 107
    rows += T._flat(112, 10)                                # 261..270
    return T._bars(rows + list(after))


def _setup(bars, source="STOP_EXIT"):
    return C.make_setup(source, LEVELS, 115, 107, bars[ANCHOR]["date"])


def _check(bars, i, price, regime="strong_bull", history=None):
    history = bars[:i] if history is None else history
    return C.evaluate(_setup(bars), bars=history, i=len(history), flags={"armed": True, "above": False}, price=price,
                      day_low=price * 0.99, regime=regime, triggers=("NH52",))


def _policy():
    return C.policy_for("KR", source="STOP_EXIT")


# ---------------------------------------------------------------- the signal
def test_signal_only_on_the_first_session_at_the_252_close_high():
    bars = _bars(after=(NEW_HIGH, (131, 134, 130, 133)))
    fired = _check(bars, SIGNAL, 131.0)["trigger"]
    assert (fired["trigger"], fired["label"], fired["high252"]) == ("NH52", "52주 신고가 매수", 130)
    assert fired["stop"] == pytest.approx(131 * 0.93) and fired["stop_rule"] == "NH52_PCT"
    assert fired["target"] == pytest.approx(131 * 1.20) and fired["target_rule"] == "nh52_2a"
    assert fired["rr"] == pytest.approx(0.20 / 0.07, abs=1e-3) and fired["rr"] >= fired["rr_floor"]
    assert _check(bars, SIGNAL, 130.0)["trigger"]["trigger"] == "NH52"                    # at the high counts
    assert _check(bars, SIGNAL, 129.9)["checks"] == {"NH52": "below_level"}
    assert _check(bars, SIGNAL + 1, 135.0)["checks"] == {"NH52": "prev_close_new_high"}  # yesterday already was one
    tie = _bars(after=((113, 131, 112.5, 130),))                                          # yesterday tied the high
    assert _check(tie, SIGNAL + 1, 135.0, history=tie)["checks"] == {"NH52": "prev_close_new_high"}


def test_fewer_than_252_closes_is_unknown_and_never_a_signal():
    bars = _bars()
    short = _check(bars, SIGNAL, 131.0, history=bars[20:SIGNAL])                          # 251 completed closes
    assert short["trigger"] is None and short["checks"] == {"NH52": "history_short"}
    assert _check(bars, SIGNAL, 131.0, history=bars[19:SIGNAL])["trigger"]["trigger"] == "NH52"   # exactly 252


@pytest.mark.parametrize("regime", ["sideways", "moderate_bear", "strong_bear", None])
def test_signal_needs_a_bull_previous_session(regime):
    out = _check(_bars(), SIGNAL, 131.0, regime=regime)
    assert out["trigger"] is None and out["checks"] == {"NH52": "non_bull_regime"}
    assert out["regime_missing"] is (regime is None)                                      # missing is not bull


@pytest.mark.parametrize("regime", C.BULL_REGIMES)
def test_every_bull_label_buys_with_the_seven_percent_stop(regime):
    assert _check(_bars(), SIGNAL, 131.0, regime=regime)["trigger"]["stop"] == pytest.approx(131 * 0.93)


# ---------------------------------------------------------------- switches
def test_switch_default_is_kr_stop_exits_and_empty_restores_the_level_rule(monkeypatch):
    assert C.nh52_live_markets() == {"KR"}
    policy = _policy()
    assert policy["primary_rule"] == "NH52" and policy["campaign_rules"] == ("L97", "SS", "NH52")
    for source in ("LOCATION_SKIP", "ENTER_BLOCKED", None):                               # held-off watches: untouched
        assert C.policy_for("KR", source=source) is C.POLICY
    assert C.policy_for("US", source="STOP_EXIT") is C.POLICY
    monkeypatch.setenv("REENTRY_V3_NH52_LIVE_MARKETS", "")                                # rollback
    assert C.nh52_live_markets() == set() and _policy() is C.POLICY
    assert LIVE.primary_rule("KR", "STOP_EXIT") == "L97"


def test_us_keeps_ma20r_and_a_market_named_by_both_switches_trades_ma20r(monkeypatch):
    monkeypatch.setenv("REENTRY_V3_MA20R_LIVE_MARKETS", "US")
    us = C.policy_for("US", source="STOP_EXIT")
    assert us["primary_rule"] == "MA20R" and us["campaign_rules"] == ("L97", "SS", "MA20R")
    assert _policy()["primary_rule"] == "NH52"
    monkeypatch.setenv("REENTRY_V3_MA20R_LIVE_MARKETS", "US,KR")
    both = _policy()
    assert both["primary_rule"] == "MA20R" and "NH52" not in both["campaign_rules"]
    assert C.policy_for("KR", policy=both, source="STOP_EXIT") is both


# ---------------------------------------------------------------- the watch ledger
STOPPED = (NEW_HIGH,                         # 271: attempt 1 at 131, stop 121.83
           (130, 131, 120, 125),             # 272: stopped
           (126, 133, 125.5, 132),           # 273: a first new high the session after a stop -> rest
           (131, 131.5, 125, 126),
           (127, 135, 126.5, 134),           # 275: attempt 2
           (133, 134, 123, 127),             # 276: stopped
           (127, 129, 126, 128),
           (129, 137, 128.5, 136),           # 278: attempt 3
           (135, 136, 125, 128),             # 279: stopped
           (128, 130, 127, 129),
           (130, 139, 129.5, 138),           # 281: a fourth first new high -> no attempt left
           (138, 139, 137, 138))


def test_three_attempts_at_most_and_one_idle_session_after_a_stop():
    bars = _bars(after=STOPPED)
    ledger = C.replay(_setup(bars), bars, ANCHOR, regime_at=BULL, policy=_policy())
    assert ledger["rule_ids"]["primary_rule"] == "NH52"
    attempts = ledger["campaigns"]["NH52"]["attempts"]
    assert [a["date"] for a in attempts] == [bars[i]["date"] for i in (271, 275, 278)]
    assert [a["exit_reason"] for a in attempts] == ["stop"] * 3
    assert attempts[0]["stop0"] == pytest.approx(131 * 0.93) and attempts[0]["high252"] == 130
    assert ledger["next"]["NH52"]["eligible"] is False and ledger["next"]["NH52"]["reason"] == "max_attempts"


def test_a_non_bull_signal_day_is_counted_but_uses_no_attempt_and_blocks_nothing():
    bars = _bars(after=STOPPED)
    quiet = C.replay(_setup(bars), bars, ANCHOR, regime_at=lambda day: "sideways", policy=_policy())
    assert quiet["campaigns"]["NH52"]["attempts"] == []
    assert quiet["trigger_stats"]["checks"]["NH52"]["non_bull_regime"] == 5               # 271, 273, 275, 278, 281
    first_day = bars[SIGNAL]["date"]
    mixed = C.replay(_setup(bars), bars, ANCHOR, policy=_policy(),
                     regime_at=lambda day: "sideways" if day == first_day else "strong_bull")
    first = mixed["campaigns"]["NH52"]["attempts"][0]
    assert (first["attempt"], first["date"]) == (1, bars[273]["date"])


@pytest.mark.parametrize("offset,attempts", [(101, 1), (119, 1), (120, 0)])
def test_watch_runs_120_sessions_while_the_level_rules_keep_60(offset, attempts):
    bars = _bars(after=T._flat(112, offset - 11) + [NEW_HIGH] + T._flat(131, 3))
    assert bars[ANCHOR + offset]["close"] == 131
    ledger = C.replay(_setup(bars), bars, ANCHOR, regime_at=BULL, policy=_policy())
    camps = ledger["campaigns"]
    assert [a["date"] for a in camps["NH52"]["attempts"]] == [bars[ANCHOR + offset]["date"]] * attempts
    for rule in ("L97", "SS"):
        assert camps[rule]["status"] == "ENDED" and camps[rule]["end_date"] <= bars[ANCHOR + C.HORIZON]["date"]
        assert all(a["date"] <= bars[ANCHOR + C.HORIZON]["date"] for a in camps[rule]["attempts"])
    if offset == 120:
        assert (camps["NH52"]["end_reason"], camps["NH52"]["end_date"]) == ("horizon", bars[ANCHOR + 120]["date"])
    assert C.rule_horizon("NH52") == 120 and C.rule_horizon("L97") == C.rule_horizon("MA20R") == 60


def test_switch_off_ledger_has_no_nh52_campaign(monkeypatch):
    monkeypatch.setenv("REENTRY_V3_NH52_LIVE_MARKETS", "")
    bars = _bars(after=STOPPED)
    ledger = C.replay(_setup(bars), bars, ANCHOR, regime_at=BULL, policy=_policy())
    assert set(ledger["campaigns"]) == {"L97", "SS"} and ledger["rule_ids"]["primary_rule"] == "L97"
    assert ledger["elapsed"] <= C.HORIZON


# ---------------------------------------------------------------- orders
def _nh52_item(n=1, source="STOP_EXIT"):
    item = TL._item(n, trigger="NH52", live_rule="NH52", rr=2.857, source=source)
    item.update(stop=12150 * 0.93, target=14580.0, stop_rule="NH52_PCT", target_rule="nh52_2a", high252=12100.0,
                attempts={"NH52": {"attempt": 1, "max": 3, "prior": []}})
    return item


def test_kr_orders_nh52_for_stop_exits_and_keeps_the_level_rule_for_held_off_watches(tmp_path, live_on, monkeypatch):
    items = {"ev1": _nh52_item(1), "ev2": TL._item(2),                       # ev2: a stop exit's L97 retest, record only
             "ev3": TL._item(3, source="LOCATION_SKIP")}                     # ev3: a held-off watch still trades L97
    records = [TL._record(1), TL._record(2), TL._record(3)]
    executor = TL.FakeExecutor()
    _, results = TL._process(tmp_path, records, items, executor)
    assert sorted((r["ticker"], r["signal"], r["status"]) for r in results) == [
        ("000001", "NH52", "BOUGHT"), ("000003", "RETEST", "BOUGHT")]
    scenario = next(e["scenario"] for e in executor.calls[0][1] if e["ticker"] == "000001")
    meta = scenario["reentry"]
    assert (meta["signal"], meta["rule"], meta["band_level"], meta["band_basis"]) == ("NH52", "NH52", 12100.0, "high252")
    assert scenario["stop_loss"] == pytest.approx(12150 * 0.93) and scenario["target_price"] == 14580.0
    assert scenario["trigger_type"] == "재진입(52주 신고가 매수)"
    monkeypatch.setenv("REENTRY_V3_NH52_LIVE_MARKETS", "")                   # rollback: L97 trades again, NH52 is a record
    off = TL.FakeExecutor()
    (tmp_path / "off").mkdir()                                               # a fresh journal
    _, results = TL._process(tmp_path / "off", records[:2], items, off)
    assert [(r["ticker"], r["signal"], r["status"]) for r in results] == [("000002", "RETEST", "BOUGHT")]


def test_us_never_orders_an_nh52_item(tmp_path, live_on):
    executor = TL.FakeExecutor()
    _, results = TL._process(tmp_path, [TL._record(1)], {"ev1": _nh52_item(1)}, executor, now=TL.US_1350, market="US")
    assert results == [] and executor.calls == []


def test_fresh_quote_band_stop_cap_and_messages():
    assert LIVE.price_in_band("NH52", 100, 100) and LIVE.price_in_band("NH52", 100, 130)
    assert not LIVE.price_in_band("NH52", 100, 99.9) and not LIVE.price_in_band("NH52", None, 100)
    scenario = LIVE.build_scenario(_nh52_item(), TL._record(), "KR")
    bull = LIVE.apply_stop_cap(json.loads(json.dumps(scenario)), 12150.0, "strong_bull")
    assert bull["stop_loss"] == pytest.approx(12150 * 0.93) and "stop_capped_by_tracker_regime" not in bull["reentry"]
    capped = LIVE.apply_stop_cap(json.loads(json.dumps(scenario)), 12150.0, "sideways")   # tracker regime cap: 6 %
    assert capped["stop_loss"] == pytest.approx(12150 * 0.94)
    assert capped["reentry"]["stop_capped_by_tracker_regime"] == "sideways"
    assert LIVE.entry_message_line(scenario, "KR") == (
        "🔁 재진입 매수 (52주 신고가 매수, 1/3번째 시도)\n이전에 손절했던 종목입니다. 손절 뒤 다시 1년 최고 종가를 넘어섰습니다.\n")
    assert LIVE.entry_message_line(scenario, "KR", language="en") == (
        "🔁 Re-entry Buy (new 52-week closing high, attempt 1/3)\n"
        "We stopped out of this stock earlier. It moved back above its highest close of the past year after the stop.\n")
    assert LIVE.holding_tag(scenario, "KR") == "🔁 재진입 종목 (52주 신고가 매수, 1/3번째 시도)\n"
    assert LIVE.holding_tag(scenario, "KR", language="en") == (
        "🔁 Re-entry position (new 52-week closing high, attempt 1/3)\n")
    rationale = LIVE.deterministic_record(_nh52_item(), "KR")["scenario"]["rationale"]
    assert "손절 뒤 다시 1년 최고 종가를 넘어섰습니다." in rationale


# ---------------------------------------------------------------- runtime (decision run)
def _runtime(tmp_path, monkeypatch, regime):
    bars = _bars(after=(NEW_HIGH, (131, 134, 130, 133)))
    db = tmp_path / "t.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE trading_history (account_key TEXT, ticker TEXT, company_name TEXT, buy_date TEXT, "
                 "buy_price REAL, sell_date TEXT, sell_price REAL, profit_rate REAL, trigger_type TEXT, "
                 "exit_kind TEXT, scenario TEXT)")
    conn.execute("CREATE TABLE watchlist_history (id INTEGER PRIMARY KEY, ticker TEXT, company_name TEXT, "
                 "analyzed_date TEXT, current_price REAL, buy_score INTEGER, min_score INTEGER, decision TEXT, "
                 "skip_reason TEXT, trigger_type TEXT, scenario TEXT, was_traded INTEGER DEFAULT 0)")
    conn.execute("INSERT INTO trading_history VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 ("acct", "000001", "YC", bars[255]["date"] + " 10:00:00", 115, bars[ANCHOR]["date"] + " 14:00:00",
                  107, -6.96, "t", "stop",
                  json.dumps({"trading_scenarios": {"key_levels": {k: str(v) for k, v in LEVELS.items()}}})))
    conn.commit()
    conn.close()
    monkeypatch.setattr(V3, "LOOKBACK_DAYS", 400)
    monkeypatch.setattr(V3.V2, "kr_regime", lambda rows, day: regime)
    monkeypatch.setattr(LIVE, "kis_master_sector", lambda ticker: None)
    monkeypatch.setenv("REENTRY_V3_DETERMINISTIC", "true")
    sent = []
    monkeypatch.setattr(V3, "emit_event", lambda name, **kw: sent.append((name, kw)) or {"ok": 1})
    frames = {"000001": bars, "__benchmark_rows": {"000001": bars}, "__regime_rows": bars}
    root = tmp_path / "rt"
    executor = TL.FakeExecutor()

    def run(completed_index, **kw):
        return V3.run("KR", bars[completed_index]["date"], collector=lambda t, c: frames, db_path=db, root=root,
                      reports_root=tmp_path, archive_db=None, live_executor=executor, now_fn=lambda: TL.KR_1400, **kw)

    def quote(ticker):
        return {"price": 131.0, "low": 112.5, "open": 113.0, "high": 132.0, "volume": 900.0,
                "observed_at": bars[SIGNAL]["date"] + "T06:08:00+00:00", "source": "test"}
    return bars, root, sent, run, quote, executor


def _decision(root, day):
    state = json.loads((root / "reentry_v3_state_kr.json").read_text())
    return state["watches"][0], state["watches"][0]["decisions"][day]


def test_decision_run_orders_the_first_new_high_after_a_bull_session(tmp_path, monkeypatch, live_on):
    bars, root, sent, run, quote, executor = _runtime(tmp_path, monkeypatch, "strong_bull")
    run(SIGNAL - 1)
    day = bars[SIGNAL]["date"]
    summary = run(SIGNAL - 1, phase="intraday", decision_day=day, quote_fn=quote)
    assert summary["new_triggers"] == 1 and summary["live_results"] == {"BOUGHT": 1} and summary["llm_calls"] == 0
    entry = executor.calls[0][1][0]
    meta = entry["scenario"]["reentry"]
    assert (entry["signal"], meta["rule"], meta["band_level"], meta["approval"]) == ("NH52", "NH52", 130, "deterministic")
    assert entry["scenario"]["stop_loss"] == pytest.approx(131 * 0.93)
    assert entry["scenario"]["target_price"] == pytest.approx(131 * 1.20)
    watch, decision = _decision(root, day)
    assert decision["trigger"]["trigger"] == "NH52" and decision["regime"] == "strong_bull"
    assert watch["live"][day]["status"] == "BOUGHT" and watch["ledger"]["rule_ids"]["primary_rule"] == "NH52"
    run(SIGNAL)                                                               # close: the real buy is attempt 1
    watch, _ = _decision(root, day)
    first = watch["ledger"]["campaigns"]["NH52"]["attempts"][0]
    assert (first["real"], first["mode"], first["entry"], first["attempt"]) == (True, "INTRADAY", 131.0, 1)


def test_decision_run_records_a_non_bull_new_high_without_an_order(tmp_path, monkeypatch, live_on):
    bars, root, sent, run, quote, executor = _runtime(tmp_path, monkeypatch, "sideways")
    run(SIGNAL - 1)
    day = bars[SIGNAL]["date"]
    summary = run(SIGNAL - 1, phase="intraday", decision_day=day, quote_fn=quote)
    assert summary["new_triggers"] == 0 and summary["live_results"] == {} and executor.calls == []
    assert summary["intraday"]["near_misses"] == 1
    watch, decision = _decision(root, day)
    assert decision["trigger"] is None and decision["checks"]["NH52"] == {"NH52": "non_bull_regime"}
    [miss] = [kw["attributes"] for name, kw in sent if name == "reentry_v3.shadow_near_miss"]
    assert (miss["trigger"], miss["reason"], miss["regime"], miss["source"]) == (
        "NH52", "non_bull_regime", "sideways", "STOP_EXIT")
    run(SIGNAL)
    watch, _ = _decision(root, day)
    assert watch["ledger"]["campaigns"]["NH52"]["attempts"] == []            # no attempt used


def test_only_an_nh52_market_reads_the_longer_daily_history(monkeypatch):
    import pandas as pd
    import pandas_market_calendars as mcal

    from tools import run_reentry_v3_shadow as R
    days = {}
    monkeypatch.setattr(R.collectors, "HISTORY_DAYS", R.collectors.HISTORY_DAYS)          # restored after the test
    monkeypatch.setattr(R.collectors, "collect_kr",
                        lambda t, c, cache_dir=None: days.update(KR=R.collectors.HISTORY_DAYS) or {})
    monkeypatch.setattr(R.collectors, "collect_us", lambda t, c: days.update(US=R.collectors.HISTORY_DAYS) or {})
    monkeypatch.setattr(R, "_kospi_rows", lambda completed, cache_dir=None: [])
    monkeypatch.setattr(R, "us_k8b", lambda completed: None)
    R.collect("KR", [], "2026-12-04")
    R.collect("US", [], "2026-12-04")
    assert days == {"KR": R.NH52_HISTORY_DAYS, "US": R.HISTORY_DAYS} == {"KR": 570, "US": 480}
    # 252 closes before the first session of a 120-session watch, on the real KRX calendar
    end = pd.Timestamp("2026-12-04")
    sessions = len(mcal.get_calendar("XKRX").schedule(end - pd.Timedelta(days=R.NH52_HISTORY_DAYS), end))
    assert sessions >= C.NH52_BARS + C.NH52_HORIZON
    monkeypatch.setenv("REENTRY_V3_NH52_LIVE_MARKETS", "")
    R.collect("KR", [], "2026-12-04")
    assert days["KR"] == R.HISTORY_DAYS


def test_feature_status_shows_the_switch():
    from tools import feature_status as fs
    state = lambda env: {r["id"]: r for r in fs.evaluate_all(env=env, crontab="")}["reentry_nh52"]["state"]  # noqa: E731
    assert state({"REENTRY_V3_LIVE_ENABLED": "true"}) == "LIVE"
    assert state({}) == "SHADOW"                                              # signals recorded, no order
    assert state({"REENTRY_V3_LIVE_ENABLED": "true", "REENTRY_V3_NH52_LIVE_MARKETS": ""}) == "OFF"
