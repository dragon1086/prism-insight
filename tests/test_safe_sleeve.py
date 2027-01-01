import pytest

from prism_core import safe_sleeve as s

LIQ = [("A", 1000.0, 0.03), ("B", 400.0, 0.03)]


def plan(total, cash, parked, products, **kw):
    return s.plan(total, cash, parked, products, min_yield=0.01, **kw)


def test_parks_cash_above_band_and_caps_by_traded_value():
    p = plan(1000, 1000, 0, [("A", 1e6, 0.03)])
    assert p["target"] == 800 and p["trade"] == 800 and p["reason"] == "OK"
    capped = plan(1000, 1000, 0, LIQ)
    assert [leg["amount"] for leg in capped["legs"]] == [50.0, 20.0]   # 5 % of each product's traded value
    assert capped["reason"] == "CAPPED" and capped["deferred"] == 730


def test_band_edges():
    big = [("A", 1e6, 0.03)]
    assert plan(1000, 49, 500, big)["trade"] == -151                   # below 5 %: back to 20 %
    assert plan(1000, 401, 0, big)["trade"] == 201                     # above 40 %: back to 20 %
    for cash in (50, 200, 400):
        assert plan(1000, cash, 500, big)["reason"] == "IN_BAND"
    assert plan(1000, 49, 0, big)["reason"] == "BELOW_THRESHOLD"       # nothing parked to sell
    assert plan(1000, 1000, 0, big, room=50)["trade"] == 50
    assert plan(1000, 900, 60, big, room=-10)["trade"] == 0      # over the ceiling is held, not sold


def test_unknown_or_low_yield_never_buys_but_still_sells():
    assert plan(1000, 1000, 0, [("A", 1e6, None)])["reason"] == "MISSING_YIELD"
    assert plan(1000, 1000, 0, [("A", 1e6, 0.002)])["reason"] == "YIELD_BELOW_MIN"
    assert plan(1000, 1000, 0, [("A", None, 0.03)])["reason"] == "MISSING_LIQUIDITY"
    assert plan(1000, 40, 500, [("A", 1e6, None)])["trade"] == -160
    assert s.MIN_YIELD == {"KR": 0.01, "US": 0.02}


def test_switch_defaults_off(monkeypatch):
    for name in ("SAFE_SLEEVE_MODE", "SAFE_SLEEVE_LIVE_ACCOUNTS"):
        monkeypatch.delenv(name, raising=False)
    assert s.mode() == "off"
    for raw, want in (("live", "live"), ("observe", "observe"), ("on", "off")):
        monkeypatch.setenv("SAFE_SLEEVE_MODE", raw)
        assert s.mode() == want
    assert s.markets() == ("KR", "US")
    assert s.live_accounts("KR") == ()                                 # live without a named account buys nowhere
    monkeypatch.setenv("SAFE_SLEEVE_LIVE_ACCOUNTS", "KR:main account, US:, KR, *")
    assert s.live_accounts("KR") == ()                                 # named, but the mode is not live
    monkeypatch.setenv("SAFE_SLEEVE_MODE", "live")
    assert s.live_accounts("KR") == ("main account",) and s.live_accounts("US") == ()


def test_a_missing_or_malformed_ceiling_buys_nothing(monkeypatch):
    monkeypatch.delenv("SAFE_SLEEVE_MAX_SHARE", raising=False)
    assert s.max_share("KR") == 0.0
    for market in ("KR", "US"):                                        # one number covers both markets
        assert [s.max_share(market, raw) for raw in ("", " ", "5%", "5", "-1", "nan", "0.05", "1")] == [0, 0, 0, 0, 0, 0, 0.05, 1]


@pytest.mark.parametrize("raw, kr, us", [
    ("KR:0.4,US:0.05", 0.4, 0.05), (" us:0.05 , kr:0.4 ", 0.4, 0.05), ("KR:0.4", 0.4, 0),
    ("KR:0.4,US:5", 0.4, 0), ("KR:0.4,US:", 0.4, 0), ("KR:0,4,US:0.05", 0, 0.05),
    ("KR:0.4,KR:0.05", 0, 0), ("0.05,KR:0.4", 0.4, 0), ("KR:0.4 US:0.05", 0, 0), ("0.4,0.05", 0, 0), ("KR=0.4,US=0.05", 0, 0),
])
def test_each_market_can_have_its_own_ceiling(monkeypatch, raw, kr, us):
    monkeypatch.setenv("SAFE_SLEEVE_MAX_SHARE", raw)
    assert (s.max_share("KR"), s.max_share("US")) == (kr, us)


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
