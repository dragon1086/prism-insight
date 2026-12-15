"""REENTRY_V3_REOPEN_ON_STOP_MARKETS: an NH52 stop-exit watch per stop exit instead of one per ticker (default off)."""
import json
import sqlite3

import test_reentry_nh52 as N

from prism_core import reentry_campaign as C

code_default, live_on = N.code_default, N.live_on           # the NH52 code default (KR) and the LIVE kill switch
SCENARIO = json.dumps({"trading_scenarios": {"key_levels": {k: str(v) for k, v in N.LEVELS.items()}},
                       "fundamental_check": {"all_passed": True}})


def _two_stops(tmp_path, monkeypatch, skips=False):
    """N._runtime (stop-out on bar 260) plus a second stop-out of the same ticker on bar 265, inside the first watch."""
    bars, root, _, run, quote, executor = N._runtime(tmp_path, monkeypatch, "strong_bull")
    conn = sqlite3.connect(tmp_path / "t.sqlite")
    conn.execute("INSERT INTO trading_history VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 ("acct", "000001", "YC", bars[262]["date"] + " 10:00:00", 112.5, bars[265]["date"] + " 14:00:00",
                  112, -0.44, "t", "stop", SCENARIO))
    for i in (261, 264) if skips else ():                   # two held-off analyses of the same ticker
        conn.execute("INSERT INTO watchlist_history (ticker, company_name, analyzed_date, current_price, buy_score, "
                     "min_score, decision, skip_reason, trigger_type, scenario) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     ("000001", "YC", bars[i]["date"] + " 10:00:00", 112, 4, 5, "no entry", "score", "t", SCENARIO))
    conn.commit()
    conn.close()
    return bars, root, run, quote, executor


def _watches(root, source="STOP_EXIT"):
    state = json.loads((root / "reentry_v3_state_kr.json").read_text())
    return [w for w in state["watches"] if w["source"] == source]


def test_default_off_keeps_one_watch_per_ticker(tmp_path, monkeypatch, live_on):
    assert C.reopen_on_stop_markets() == set() and not C.reopens_on_stop("KR", "STOP_EXIT")
    bars, root, run, _, _ = _two_stops(tmp_path, monkeypatch)
    run(N.SIGNAL - 1)
    assert [w["row"]["exit_date"] for w in _watches(root)] == [bars[N.ANCHOR]["date"]]


def test_kr_on_opens_a_watch_for_the_second_stop_and_keeps_the_first(tmp_path, monkeypatch, live_on):
    monkeypatch.setenv("REENTRY_V3_REOPEN_ON_STOP_MARKETS", "KR")
    bars, root, run, _, _ = _two_stops(tmp_path, monkeypatch)
    run(N.SIGNAL - 1)
    watches = _watches(root)
    assert [w["row"]["exit_date"] for w in watches] == [bars[N.ANCHOR]["date"], bars[265]["date"]]
    assert len({w["watch_id"] for w in watches}) == 2 and all(w["status"] == "ACTIVE" for w in watches)
    assert all(w["ledger"]["rule_ids"]["primary_rule"] == "NH52" for w in watches)


def test_two_live_watches_signalling_on_one_day_place_one_order(tmp_path, monkeypatch, live_on):
    monkeypatch.setenv("REENTRY_V3_REOPEN_ON_STOP_MARKETS", "KR")
    bars, root, run, quote, executor = _two_stops(tmp_path, monkeypatch)
    run(N.SIGNAL - 1)
    day = bars[N.SIGNAL]["date"]
    summary = run(N.SIGNAL - 1, phase="intraday", decision_day=day, quote_fn=quote)
    assert summary["new_triggers"] == 2 and summary["intraday"]["quotes"] == 1      # one quote read for the ticker
    assert summary["live_results"] == {"BOUGHT": 1, "SKIPPED": 1}
    assert [len(entries) for _, entries in executor.calls] == [1]
    statuses = sorted((w.get("live") or {}).get(day, {}).get("status", "none") for w in _watches(root))
    assert statuses == ["BOUGHT", "none"]


def test_held_off_watches_keep_the_per_ticker_dedupe(tmp_path, monkeypatch, live_on):
    monkeypatch.setenv("REENTRY_V3_REOPEN_ON_STOP_MARKETS", "KR")
    assert not C.reopens_on_stop("KR", "LOCATION_SKIP") and not C.reopens_on_stop("KR", "ENTER_BLOCKED")
    bars, root, run, _, _ = _two_stops(tmp_path, monkeypatch, skips=True)
    run(N.SIGNAL - 1)
    assert [w["row"]["exit_date"] for w in _watches(root, "LOCATION_SKIP")] == [bars[261]["date"]]
    assert len(_watches(root)) == 2


def test_a_us_only_value_leaves_kr_unchanged_and_us_rules_never_reopen(tmp_path, monkeypatch, live_on):
    monkeypatch.setenv("REENTRY_V3_REOPEN_ON_STOP_MARKETS", "US")
    assert not C.reopens_on_stop("US", "STOP_EXIT")                  # US stop exits trade the level rule here ...
    monkeypatch.setenv("REENTRY_V3_MA20R_LIVE_MARKETS", "US")
    assert not C.reopens_on_stop("US", "STOP_EXIT")                  # ... or MA20R in production: never NH52 as primary
    assert C.reopens_on_stop("US", "STOP_EXIT", "NH52")              # the pinned NH52 watch does (2026-12-15)
    assert not C.reopens_on_stop("US", "LOCATION_SKIP", "NH52")
    monkeypatch.setenv("REENTRY_V3_REOPEN_ON_STOP_MARKETS", "KR,US")
    assert C.reopens_on_stop("KR", "STOP_EXIT") and not C.reopens_on_stop("US", "STOP_EXIT")
    monkeypatch.setenv("REENTRY_V3_REOPEN_ON_STOP_MARKETS", "US")
    _, root, run, _, _ = _two_stops(tmp_path, monkeypatch)
    run(N.SIGNAL - 1)
    assert len(_watches(root)) == 1


def test_us_setup_reopens_the_pinned_nh52_watch_and_keeps_one_ma20r_watch(tmp_path, monkeypatch, live_on):
    """The US production set-up on the KR fixture (as tests/test_reentry_nh52_add.us_setup): MA20R trades the stop,
    NH52 is added as a pinned watch. The switch opens a pinned watch per stop; the MA20R watch stays one per ticker."""
    monkeypatch.setenv("REENTRY_V3_NH52_LIVE_MARKETS", "")
    monkeypatch.setenv("REENTRY_V3_MA20R_LIVE_MARKETS", "KR")
    monkeypatch.setenv("REENTRY_V3_NH52_ADD_MARKETS", "KR")
    monkeypatch.setenv("REENTRY_V3_REOPEN_ON_STOP_MARKETS", "KR")
    bars, root, run, _, _ = _two_stops(tmp_path, monkeypatch)
    run(N.SIGNAL - 1)
    watches = _watches(root)
    assert sorted(w["row"]["exit_date"] for w in watches if w.get("rule") == "NH52") == sorted(
        [bars[N.ANCHOR]["date"], bars[265]["date"]])
    assert [w["row"]["exit_date"] for w in watches if w.get("rule") != "NH52"] == [bars[N.ANCHOR]["date"]]
    assert len({w["watch_id"] for w in watches}) == 3


def test_the_rule_follows_the_nh52_switch(monkeypatch):
    monkeypatch.setenv("REENTRY_V3_REOPEN_ON_STOP_MARKETS", "KR")
    monkeypatch.setenv("REENTRY_V3_NH52_LIVE_MARKETS", "")           # NH52 rolled back: the level rule dedupes again
    assert not C.reopens_on_stop("KR", "STOP_EXIT")


def test_feature_status_shows_the_switch():
    from tools import feature_status as fs
    state = lambda env: {r["id"]: r for r in fs.evaluate_all(env=env, crontab="")}["reentry_reopen_on_stop"]["state"]  # noqa: E731
    assert state({}) == "OFF" and state({"REENTRY_V3_LIVE_ENABLED": "true"}) == "OFF"
    assert state({"REENTRY_V3_REOPEN_ON_STOP_MARKETS": "KR"}) == "SHADOW"
    assert state({"REENTRY_V3_REOPEN_ON_STOP_MARKETS": "KR", "REENTRY_V3_LIVE_ENABLED": "true"}) == "LIVE"
