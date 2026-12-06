"""tools/virtual_capacity_ledger.py: simulated large-book fills of real trades; fake rows and bars, no network."""
import argparse
import ast
import json
import math
import re
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import virtual_capacity_ledger as V  # noqa: E402

from prism_core import add_plan  # noqa: E402
from prism_core.micro_split_live import weighted_entry  # noqa: E402

NOW = datetime(2026, 12, 4, 18, 0, tzinfo=ZoneInfo("Asia/Seoul"))   # Friday, after the KR close
SESSIONS = [day for day in (date(2026, 7, 1) + timedelta(days=n) for n in range(157))
            if add_plan.is_session("KR", day)]
BUY, ADD, SELL = SESSIONS[-40], SESSIONS[-38], SESSIONS[-35]   # five sessions to buy, 35 left to sell
TICKER = "005930"


def bars(volume=1_000_000, drop=()):
    """Deterministic closes around 10,000 KRW; traded value is about 10 billion KRW a session."""
    return [{"date": day.isoformat(), "close": 10_000 + 150 * math.sin(n * 1.3) + 5 * n, "volume": volume}
            for n, day in enumerate(SESSIONS) if day not in drop]


def micro_scenario(legs):
    return json.dumps({"micro_split": {
        "contract": "micro-split-live-v1", "unit_amount": "1000000", "allocation": str(sum(a for _, a, _ in legs)),
        "legs": [{"kind": "ADD" if n else "INITIAL", "allocation": str(allocation), "price": str(price),
                  "at": f"{day.isoformat()}T10:00:00+09:00"} for n, (day, allocation, price) in enumerate(legs)]}})


def make_db(path, *, history=(), holdings=(), prefix=""):
    conn = sqlite3.connect(path)
    conn.execute(f"CREATE TABLE {prefix}trading_history (id INTEGER PRIMARY KEY, account_key TEXT, ticker TEXT, "
                 "buy_price REAL, buy_date TEXT, sell_price REAL, sell_date TEXT, profit_rate REAL, scenario TEXT)")
    conn.execute(f"CREATE TABLE {prefix}stock_holdings (id INTEGER PRIMARY KEY, account_key TEXT, ticker TEXT, "
                 "buy_price REAL, buy_date TEXT, scenario TEXT)")
    conn.executemany(f"INSERT INTO {prefix}trading_history (account_key, ticker, buy_price, buy_date, sell_price, "
                     "sell_date, profit_rate, scenario) VALUES (?,?,?,?,?,?,?,?)", history)
    conn.executemany(f"INSERT INTO {prefix}stock_holdings (account_key, ticker, buy_price, buy_date, scenario) "
                     "VALUES (?,?,?,?,?)", holdings)
    conn.commit()
    conn.close()
    return path


def closed_row(legs=None, sell_price=11_000.0, account="acct-1", ticker=TICKER):
    """A trading_history row the way sell_stock writes it: cost-weighted entry and its profit rate."""
    legs = legs or [(BUY, 0.3, 10_000.0), (ADD, 0.2, 10_400.0)]
    entry = float(weighted_entry([{"allocation": str(a), "price": str(p)} for _, a, p in legs]))
    return (account, ticker, entry, f"{legs[0][0]} 10:00:00", sell_price, f"{SELL} 10:30:00",
            (sell_price / entry - 1) * 100, micro_scenario(legs))


def args(tmp_path, **changes):
    values = dict(market="kr", since="2026-01-01", out_dir=str(tmp_path / "out"), participation=0.10,
                  stress_participation=0.05, aum=None, dry_run=False, orderbook_dir=str(tmp_path / "orderbook"),
                  db=str(tmp_path / "db.sqlite"))
    return argparse.Namespace(**{**values, **changes})


def run(tmp_path, capsys=None, feed=None, **changes):
    feed = bars() if feed is None else feed
    assert V.run(args(tmp_path, **changes), now=NOW, fetch=lambda *_: feed, pause=lambda _: None) == 0
    out = tmp_path / "out"
    lines = [json.loads(text) for text in (out / "ledger_kr_20261204.jsonl").read_text().splitlines()]
    return lines, json.loads((out / "summary_kr_20261204.json").read_text())


def test_tiny_book_reproduces_the_real_ledger_return(tmp_path):
    row = closed_row()
    make_db(tmp_path / "db.sqlite", history=[row])
    (line,), summary = run(tmp_path, aum=(1e4,))        # a 1,000 KRW slot against ~10 billion KRW a session
    assert line["simulated"] is True and line["status"] == "DONE" and line["base"]["fill_ratio"] == 1.0
    for block in (line["base"], line["stress"]):
        for impact in block["impact"].values():
            assert impact["pnl_pct"] == pytest.approx(row[6], abs=1e-2)
            assert impact["avg_buy_price"] == pytest.approx(row[2], rel=1e-4)
            assert impact["sell_sessions"] == 1
    assert [leg["session"] for leg in line["real_legs"]] == [BUY.isoformat(), ADD.isoformat()]
    tier = summary["tiers"][0]
    assert summary["simulated"] is True and tier["real_ledger"]["trades"] == 1
    assert tier["simulated_by_impact_y"]["1.0"]["win_rate_pct"] == tier["real_ledger"]["win_rate_pct"] == 100.0


def test_participation_cap_carries_the_rest_to_later_sessions_and_keeps_the_total(tmp_path):
    make_db(tmp_path / "db.sqlite", history=[closed_row(legs=[(BUY, 1.0, 10_000.0)])])
    (line,), _ = run(tmp_path, aum=(3e10,))              # 3 billion KRW order, ~1 billion KRW cap a session
    base, stress = line["base"], line["stress"]
    days = [day for day, _ in base["buy_fills"]]
    assert days == [day.isoformat() for day in SESSIONS[-40:-37]]         # three sessions, all before the sale
    assert sum(value for _, value in base["buy_fills"]) == pytest.approx(line["sim_order_value"])
    assert base["fill_ratio"] == 1.0 and base["buy_sessions"] == 3
    feed = {bar["date"]: bar["close"] * bar["volume"] for bar in bars()}
    assert all(value <= 0.10 * feed[day] + 0.01 for day, value in base["buy_fills"])
    # Half the participation cannot finish before the real sale: the unfilled part is dropped, not invented.
    assert stress["fill_ratio"] < 1.0 and stress["buy_sessions"] is None
    assert max(day for day, _ in stress["buy_fills"]) < SELL.isoformat()
    for impact in base["impact"].values():   # the sale is capped as well and conserves the shares bought
        assert impact["sell_sessions"] >= 2 and impact["sell_fills"][0][0] == SELL.isoformat()
    # Later sessions fill at their closes: the average is not the first-session price.
    assert base["impact"]["1.0"]["avg_buy_price"] > base["impact"]["0.5"]["avg_buy_price"] > 0


def test_larger_books_fill_less_and_pay_more(tmp_path):
    make_db(tmp_path / "db.sqlite", history=[closed_row(legs=[(BUY, 1.0, 10_000.0)])])
    lines, summary = run(tmp_path, aum=(1e8, 1e10, 3e10, 1e11, 1e12))
    ratios = [line["base"]["fill_ratio"] for line in lines]
    assert ratios == sorted(ratios, reverse=True) and ratios[0] == 1.0 and ratios[-1] < ratios[-2] < 1.0
    for small, large in zip(lines, lines[1:]):
        assert large["sim_order_to_median_value20"] > small["sim_order_to_median_value20"]
        for y in ("1.0", "0.5"):   # equal only once both books are stopped by the same cap on every session
            assert large["base"]["impact"][y]["pnl_pct"] <= small["base"]["impact"][y]["pnl_pct"]
            assert large["base"]["impact"][y]["sell_sessions"] >= small["base"]["impact"][y]["sell_sessions"]
        assert large["stress"]["fill_ratio"] <= large["base"]["fill_ratio"]
    costs = [line["real_ledger_profit_rate_pct"] - line["base"]["impact"]["1.0"]["pnl_pct"] for line in lines]
    assert 0 < costs[0] < costs[1] < costs[2] < costs[3]
    for line in lines:   # the assumed coefficient scales the cost: Y=1.0 is never better than Y=0.5
        assert line["base"]["impact"]["1.0"]["pnl_pct"] < line["base"]["impact"]["0.5"]["pnl_pct"]
    assert [tier["fill_ratio"] for tier in summary["tiers"] if tier["scenario"] == "base"] == ratios


def test_missing_bars_stay_missing_not_zero(tmp_path):
    make_db(tmp_path / "db.sqlite", history=[closed_row(), closed_row(ticker="000660")])
    feeds = {TICKER: bars(drop={ADD}), "000660": bars()[-50:]}       # a gap on a buy session; too little history

    def fetch(_market, ticker, *_):
        return feeds[ticker]
    assert V.run(args(tmp_path, aum=(1e10,)), now=NOW, fetch=fetch, pause=lambda _: None) == 0
    lines = [json.loads(text) for text in (tmp_path / "out" / "ledger_kr_20261204.jsonl").read_text().splitlines()]
    assert [line["status"] for line in lines] == ["MISSING_BARS", "MISSING_BARS"]
    assert ADD.isoformat() in lines[0]["missing"] and "fewer than 21" in lines[1]["missing"]
    for line in lines:
        assert line["base"] is None and line["stress"] is None and line["sim_order_to_median_value20"] is None
    tier = json.loads((tmp_path / "out" / "summary_kr_20261204.json").read_text())["tiers"][0]
    assert tier["status_counts"] == {"MISSING_BARS": 2} and tier["closed_trades"] == 0
    assert tier["fill_ratio"] is None and tier["real_ledger"]["win_rate_pct"] is None


def test_provider_failure_and_unreadable_rows_are_recorded_as_missing(tmp_path):
    broken = ("acct-1", "035720", 10_000.0, "not a date", 11_000.0, f"{SELL} 10:30:00", 10.0, None)
    make_db(tmp_path / "db.sqlite", history=[closed_row(), broken])

    def fetch(*_):
        raise RuntimeError("provider down")
    assert V.run(args(tmp_path, aum=(1e10,)), now=NOW, fetch=fetch, pause=lambda _: None) == 0
    lines = [json.loads(text) for text in (tmp_path / "out" / "ledger_kr_20261204.jsonl").read_text().splitlines()]
    assert {line["ticker"]: line["status"] for line in lines} == {TICKER: "MISSING_BARS", "035720": "MISSING_TRADE"}


def test_open_holding_has_buy_fills_only(tmp_path):
    make_db(tmp_path / "db.sqlite", holdings=[("acct-1", TICKER, 10_000.0, f"{BUY} 10:00:00", None)])
    (line,), summary = run(tmp_path, aum=(3e10,))       # legacy row without a micro-split block: one full slot
    assert line["status"] == "HOLDING" and line["source"] == "holding"
    assert line["real_sell_date"] is None and line["real_ledger_profit_rate_pct"] is None
    assert line["real_legs"] == [{"session": BUY.isoformat(), "slot_fraction": 1.0, "price": 10_000.0}]
    assert line["base"]["fill_ratio"] == 1.0 and len(line["base"]["buy_fills"]) == 3
    for impact in line["base"]["impact"].values():
        assert impact["avg_buy_price"] > 0 and impact["avg_sell_price"] is None and impact["pnl_pct"] is None
        assert impact["sell_fills"] == [] and impact["sell_sessions"] is None
    tier = summary["tiers"][0]
    assert tier["status_counts"] == {"HOLDING": 1} and tier["closed_trades"] == 0 and tier["fill_ratio"] is None


def test_rows_of_one_ticker_share_the_session_cap(tmp_path):
    row = closed_row(legs=[(BUY, 1.0, 10_000.0)])
    make_db(tmp_path / "db.sqlite", history=[row, row])       # two rows of one ticker bought the same session
    (first, second), summary = run(tmp_path, aum=(6e10,))     # 6 billion KRW each, ~1 billion KRW a session for both
    feed = {bar["date"]: bar["close"] * bar["volume"] for bar in bars()}
    room = sum(0.10 * feed[day.isoformat()] for day in SESSIONS[-40:-35])
    assert first["base"]["filled_value"] == pytest.approx(room) and first["base"]["fill_ratio"] < 1.0
    assert second["status"] == "NO_FILL" and second["base"]["filled_value"] == 0.0
    assert second["base"]["impact"]["1.0"] == {"avg_buy_price": None, "avg_sell_price": None, "sell_fills": [],
                                               "sell_sessions": None, "pnl_pct": None}
    assert first["status"] == "DONE" and first["base"]["impact"]["1.0"]["sell_sessions"] >= 5
    tier = summary["tiers"][0]
    assert tier["status_counts"] == {"DONE": 1, "NO_FILL": 1} and tier["closed_trades"] == 2
    assert tier["fill_ratio"] == pytest.approx(room / 12e9) and tier["real_ledger"]["trades"] == 1


def test_what_is_unsold_on_the_twentieth_session_is_sold_there(tmp_path):
    feed = [dict(bar, volume=100) if bar["date"] > SELL.isoformat() else bar for bar in bars()]
    make_db(tmp_path / "db.sqlite", history=[closed_row(legs=[(BUY, 1.0, 10_000.0)])])
    (line,), _ = run(tmp_path, feed=feed, aum=(3e10,))
    impact = line["base"]["impact"]["1.0"]
    assert line["status"] == "DONE" and impact["sell_sessions"] == V.SELL_MAX_SESSIONS
    assert impact["sell_fills"][-1][0] == SESSIONS[-35 + 19].isoformat()
    assert impact["sell_fills"][-1][1] > sum(value for _, value in impact["sell_fills"][:-1])   # cap ignored there
    assert all(value < 1e6 for _, value in impact["sell_fills"][1:-1])


def test_sale_longer_than_the_available_bars_is_in_progress(tmp_path):
    feed = bars(volume=1_000_000)
    feed[-1] = dict(feed[-1], volume=100)                # the sell session barely trades
    row = closed_row(legs=[(SESSIONS[-3], 1.0, 10_000.0)])
    make_db(tmp_path / "db.sqlite", history=[(*row[:5], f"{SESSIONS[-1]} 10:30:00", *row[6:])])
    (line,), summary = run(tmp_path, feed=feed, aum=(1e10,))
    assert line["status"] == "SELL_IN_PROGRESS"
    impact = line["base"]["impact"]["1.0"]
    assert impact["pnl_pct"] is None and impact["avg_sell_price"] is None and impact["sell_sessions"] is None
    assert len(impact["sell_fills"]) == 1                # what did sell is kept; the rest is unknown, not priced
    assert summary["tiers"][0]["real_ledger"]["trades"] == 0   # no simulated return, so no real one beside it


def test_summary_splits_wins_and_losses_and_prints_only_marked_lines(tmp_path, capsys):
    win, loss = closed_row(sell_price=12_000.0), closed_row(sell_price=9_000.0, ticker="000660")
    other_account = closed_row(account="acct-2", ticker="035720")     # the same decisions repeated on a second account
    make_db(tmp_path / "db.sqlite", history=[win, loss, other_account])
    lines, summary = run(tmp_path, capsys, aum=(1e9,))
    assert summary["accounts_seen"] == 2 and summary["trades"] == 2 and len(lines) == 2
    tier = summary["tiers"][0]
    for stats in (tier["real_ledger"], *tier["simulated_by_impact_y"].values()):
        assert stats["trades"] == 2 and stats["win_rate_pct"] == 50.0
        assert stats["avg_win_pct"] > 0 > stats["avg_loss_pct"]
        assert stats["payoff_ratio"] == pytest.approx(stats["avg_win_pct"] / -stats["avg_loss_pct"], rel=1e-3)
        assert "avg_pnl_pct" not in stats
    assert tier["simulated_by_impact_y"]["1.0"]["sell_2plus_sessions_pct"] == 0.0
    printed = capsys.readouterr().out.splitlines()
    assert printed and all(text.startswith("[SIMULATED]") for text in printed)
    assert "acct-" not in json.dumps([lines, summary]) and "acct-" not in "\n".join(printed)


def test_rerun_is_identical_and_overwrites(tmp_path):
    make_db(tmp_path / "db.sqlite", history=[closed_row()],
            holdings=[("acct-1", "000660", 10_000.0, f"{BUY} 10:00:00", None)])
    run(tmp_path)
    first = {path.name: path.read_bytes() for path in (tmp_path / "out").iterdir()}
    run(tmp_path)
    assert first == {path.name: path.read_bytes() for path in (tmp_path / "out").iterdir()}
    assert sorted(first) == ["ledger_kr_20261204.jsonl", "summary_kr_20261204.json"]
    assert len(first["ledger_kr_20261204.jsonl"].splitlines()) == 2 * len(V.DEFAULT_AUM["kr"])


def test_orderbook_snapshot_adds_a_reference_ratio_only(tmp_path):
    make_db(tmp_path / "db.sqlite", history=[closed_row(legs=[(BUY, 1.0, 10_000.0)])])
    plain, _ = run(tmp_path, aum=(1e10,))
    assert plain[0]["sim_order_to_ask10_value"] is None

    def snapshot(at, size, ticker=TICKER):
        return json.dumps({"type": "snapshot", "fetched_at": f"{BUY}T{at}+09:00", "ticker": ticker,
                           "ask_prices": [10_000 + 10 * n for n in range(10)], "ask_sizes": [size] * 9 + [None]})
    folder = tmp_path / "orderbook"
    folder.mkdir()
    (folder / f"kr_{BUY:%Y%m%d}.jsonl").write_text("\n".join([
        snapshot("09:13:00", 100), snapshot("09:53:00", 200), snapshot("09:53:00", 999, ticker="000660"),
        snapshot("10:03:00", 400), json.dumps({"type": "run_summary"}), "not json"]) + "\n")
    with_book, _ = run(tmp_path, aum=(1e10,))
    ask10 = sum((10_000 + 10 * n) * 200 for n in range(9))                 # the 09:53 snapshot, null level skipped
    assert with_book[0]["sim_order_to_ask10_value"] == pytest.approx(1e9 / ask10, rel=1e-3)
    strip = lambda line: {key: value for key, value in line.items() if key != "sim_order_to_ask10_value"}  # noqa: E731
    assert strip(with_book[0]) == strip(plain[0])                          # fills and prices are unchanged


def test_dry_run_lists_targets_without_fetching_or_writing_and_survives_a_missing_db(tmp_path, capsys):
    def fetch(*_):
        raise AssertionError("dry-run must not fetch bars")
    assert V.run(args(tmp_path, dry_run=True), now=NOW, fetch=fetch) == 0
    assert json.loads(capsys.readouterr().out)["targets"] == 0
    make_db(tmp_path / "db.sqlite", history=[closed_row()],
            holdings=[("acct-1", "000660", 10_000.0, f"{BUY} 10:00:00", None)])
    assert V.run(args(tmp_path, dry_run=True, since=None), now=NOW, fetch=fetch) == 0
    *rows, tail = capsys.readouterr().out.splitlines()
    assert rows == [f"{TICKER}\thistory\t{BUY}\t{SELL}\tlegs=2", f"000660\tholding\t{BUY}\tHOLDING\tlegs=1"]
    assert json.loads(tail) == {"type": "dry_run", "simulated": True, "market": "kr", "since": "2026-10-05",
                                "targets": 2, "accounts_seen": 1}
    assert not (tmp_path / "out").exists()


def test_us_rows_use_the_us_tables_and_the_new_york_session_of_a_kst_timestamp(tmp_path):
    pilot = json.dumps({"regime_entry_policy": {"position_fraction": 0.5}})
    make_db(tmp_path / "db.sqlite", prefix="us_", history=[
        # 23:40 KST is 09:40 in New York the same day; 08:00 KST is after the close, so the next session.
        ("acct-1", "aapl", 100.0, "2026-11-10 23:40:00", 110.0, "2026-11-17 08:00:00", 10.0, pilot)])
    feed = [dict(bar, close=bar["close"] / 100) for bar in bars()]
    assert V.run(args(tmp_path, market="us"), now=NOW, fetch=lambda *_: feed, pause=lambda _: None) == 0
    lines = [json.loads(text) for text in (tmp_path / "out" / "ledger_us_20261204.jsonl").read_text().splitlines()]
    assert [line["sim_aum"] for line in lines] == list(V.DEFAULT_AUM["us"])
    small = lines[0]                                     # $100M book: a $10M slot, half of it for a pilot entry
    assert small["ticker"] == "AAPL" and small["market"] == "us" and small["sim_order_value"] == 5e6
    assert small["real_legs"] == [{"session": "2026-11-10", "slot_fraction": 0.5, "price": 100.0}]
    assert small["real_sell_session"] == "2026-11-17" and small["status"] == "DONE"


def test_fetch_bars_reads_the_existing_providers(monkeypatch):
    import pandas as pd
    from cores import market_data
    from prism_core import us_market_data
    days = pd.DatetimeIndex(["2026-12-01", "2026-12-02"])
    calls = []

    def kr(start, end, ticker, adjusted=True):
        calls.append((start, end, ticker, adjusted))
        return pd.DataFrame({"종가": [70_000, 71_000], "거래량": [1_000, 0]}, index=days)
    monkeypatch.setattr(market_data, "get_market_ohlcv_by_date", kr)
    monkeypatch.setattr(us_market_data, "daily_history", lambda symbol, start, end: pd.DataFrame(
        {"Close": [200.5, 201.0], "Volume": [10, 20], "Stock Splits": [0.0, 0.0]}, index=days))
    assert V.fetch_bars("kr", TICKER, date(2026, 10, 1), date(2026, 12, 2)) == [
        {"date": "2026-12-01", "close": 70_000.0, "volume": 1_000.0},
        {"date": "2026-12-02", "close": 71_000.0, "volume": 0.0}]
    assert calls == [("20261001", "20261202", TICKER, False)]          # unadjusted, like the real fills
    assert V.fetch_bars("us", "AAPL", date(2026, 10, 1), date(2026, 12, 2))[1] == {
        "date": "2026-12-02", "close": 201.0, "volume": 20.0}
    monkeypatch.setattr(market_data, "get_market_ohlcv_by_date", lambda *_, **__: pd.DataFrame())
    assert V.fetch_bars("kr", TICKER, date(2026, 10, 1), date(2026, 12, 2)) == []
    monkeypatch.setattr(market_data, "get_market_ohlcv_by_date",
                        lambda *_, **__: pd.DataFrame({"종가": [1.0]}, index=days[:1]))
    assert V.fetch_bars("kr", TICKER, date(2026, 10, 1), date(2026, 12, 2)) == []   # no volume: unknown, not zero


def test_since_filters_closed_trades_by_sell_date(tmp_path):
    make_db(tmp_path / "db.sqlite", history=[closed_row()])
    assert V.load_trades("kr", tmp_path / "db.sqlite", (SELL + timedelta(days=1)).isoformat())[0] == []
    assert len(V.load_trades("kr", tmp_path / "db.sqlite", SELL.isoformat())[0]) == 1


def test_tool_is_read_only_and_never_reaches_order_code():
    source = Path(V.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = {alias.name if isinstance(node, ast.Import) else f"{node.module}.{alias.name}"
                for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom)) for alias in node.names}
    assert {name for name in imported if name.split(".")[0] not in sys.stdlib_module_names} == {
        "prism_core.add_plan", "prism_core.micro_split_live", "prism_core.runner_hold", "prism_core.time_windows",
        "prism_core.slot_weight.slot_fraction", "prism_core.us_market_data.daily_history", "cores.market_data"}
    names = {node.attr if isinstance(node, ast.Attribute) else node.id
             for node in ast.walk(tree) if isinstance(node, (ast.Attribute, ast.Name))}
    # No order, broker or messaging call: the only micro_split_live use is the pure block reader.
    assert not {name for name in names if re.search(r"(buy|sell)_stock|order|trader|telegram|publish|execute_add|"
                                                    r"apply_|record_", name, re.I)} - {"orderbook_dir"}
    assert "orderbook_dir" in names
    assert re.findall(r"micro_split_live\.(\w+)", source) == ["record"]
    strings = [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)]
    assert not any("/uapi/" in text for text in strings) and any("?mode=ro" in text for text in strings)
    sql = [text for text in strings if text.startswith("SELECT")]
    assert len(sql) == 4 and not any(re.search(r"\b(INSERT|UPDATE|DELETE|DROP|ALTER)\b", text) for text in sql)
