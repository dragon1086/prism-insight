from prism_core import safe_sleeve as s

LIQ = [("A", 1000.0, 0.03), ("B", 400.0, 0.03)]


def test_parks_cash_above_buffer_and_caps_by_traded_value():
    p = s.plan(total=1000, cash=1000, parked=0, products=[("A", 1e6, 0.03)])
    assert p["target"] == 800 and p["trade"] == 800 and p["reason"] == "OK"
    capped = s.plan(total=1000, cash=1000, parked=0, products=LIQ)
    assert [leg["amount"] for leg in capped["legs"]] == [50.0, 20.0]   # 5 % of each product's traded value
    assert capped["reason"] == "CAPPED" and capped["deferred"] == 730


def test_sells_when_stocks_took_the_cash():
    p = s.plan(total=1000, cash=50, parked=500, products=[("A", 1e6, 0.03)])
    assert p["target"] == 350 and p["trade"] == -150


def test_small_change_is_skipped():
    assert s.plan(total=1000, cash=220, parked=0, products=LIQ)["reason"] == "BELOW_THRESHOLD"


def test_unknown_or_low_yield_never_buys_but_still_sells():
    assert s.plan(1000, 1000, 0, [("A", 1e6, None)])["reason"] == "MISSING_YIELD"
    assert s.plan(1000, 1000, 0, [("A", 1e6, 0.002)])["reason"] == "YIELD_BELOW_MIN"
    assert s.plan(1000, 1000, 0, [("A", None, 0.03)])["reason"] == "MISSING_LIQUIDITY"
    assert s.plan(1000, 50, 500, [("A", 1e6, None)])["trade"] == -150


def test_switch_defaults_off(monkeypatch):
    monkeypatch.delenv("SAFE_SLEEVE_MODE", raising=False)
    assert s.mode() == "off"
    monkeypatch.setenv("SAFE_SLEEVE_MODE", "live")      # live is not implemented: stays off
    assert s.mode() == "off"
    monkeypatch.setenv("SAFE_SLEEVE_MODE", "observe")
    assert s.mode() == "observe" and s.markets() == ("KR", "US")


def test_observe_tool_writes_one_row_and_no_order(tmp_path, monkeypatch):
    import sqlite3
    import sys
    sys.path.insert(0, "tools")
    import safe_sleeve_observe as tool

    nav = tmp_path / "nav.sqlite"
    with sqlite3.connect(nav) as c:
        c.execute("CREATE TABLE account_nav_daily (market TEXT, date TEXT, total_assets REAL, cash REAL)")
        c.execute("INSERT INTO account_nav_daily VALUES ('kr', '2026-12-21', 1000, 900)")
    monkeypatch.setattr(tool, "fetch_bars", lambda m, code, day: [(100.0 + i * 0.01, 1e6) for i in range(80)])
    monkeypatch.setattr("observability.events.emit_event", lambda *a, **k: None)
    args = ["--market", "kr", "--nav-db", str(nav), "--state-db", str(tmp_path / "s.sqlite")]
    monkeypatch.delenv("SAFE_SLEEVE_MODE", raising=False)
    assert tool.main(args) == 0 and not (tmp_path / "s.sqlite").exists()        # off: nothing written
    monkeypatch.setenv("SAFE_SLEEVE_MODE", "observe")
    assert tool.main(args) == 0
    row = sqlite3.connect(tmp_path / "s.sqlite").execute("SELECT target, trade, parked_after, reason FROM sleeve_observe").fetchall()
    assert row == [(700.0, 700.0, 700.0, "OK")]
    assert tool.stats([(100.0, None)] * 80) == (None, 0.0)                      # unknown volume stays unknown
