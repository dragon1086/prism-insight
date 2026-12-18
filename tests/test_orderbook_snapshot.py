"""tools/record_orderbook_snapshot.py: read-only quote snapshots, unknown stays null, no network here."""
import argparse
import ast
import json
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import record_orderbook_snapshot as R  # noqa: E402

KST = ZoneInfo("Asia/Seoul")
KR_OPEN = datetime(2026, 12, 7, 10, 0, tzinfo=KST)                              # Monday 10:00 KST
US_OPEN = datetime(2026, 12, 7, 10, 0, tzinfo=ZoneInfo("America/New_York"))     # Monday 10:00 ET


def kr_body(**changes):
    """Shape of FHKST01010200 as read on 2026-12-06 (output1 = book, output2 = price block)."""
    book = {"aspr_acpt_hour": "100001", "total_askp_rsqn": "35751", "total_bidp_rsqn": "29232",
            "new_mkop_cls_code": "20"}
    for n in range(1, 11):
        book.update({f"askp{n}": str(190800 + 100 * n), f"askp_rsqn{n}": str(1000 + n),
                     f"bidp{n}": str(190900 - 100 * n), f"bidp_rsqn{n}": str(2000 + n)})
    book.update(changes)
    return SimpleNamespace(output1=book, output2={"stck_prpr": "190900", "antc_vol": "1624454"})


def us_body(levels=10, **head):
    """Shape of HHDFS76200100 as read on 2026-12-06 (output1 = header, output2 = book)."""
    book = {}
    for n in range(1, levels + 1):
        book.update({f"pask{n}": f"{345.5 + n / 100:.4f}", f"vask{n}": str(10 + n),
                     f"pbid{n}": f"{345.4 - n / 100:.4f}", f"vbid{n}": str(20 + n)})
    return SimpleNamespace(
        output1=[{"rsym": "DNASAAPL", "last": "345.8700", "dymd": "20261205", "dhms": "090000",
                  "bvol": "256", "avol": "230", **head}],
        output2=[book], output3=[{"iep": ""}])


def args(market, tmp_path, **changes):
    values = {"market": market, "dry_run": False, "max_tickers": 40, "universe_limit": 0,
              "out_dir": str(tmp_path / "out"), "db": str(tmp_path / "db.sqlite")}
    return argparse.Namespace(**{**values, **changes})


def make_db(tmp_path, market, tickers):
    conn = sqlite3.connect(tmp_path / "db.sqlite")
    conn.execute(f"CREATE TABLE {R.HOLDINGS_TABLE[market]} (ticker TEXT)")
    conn.executemany(f"INSERT INTO {R.HOLDINGS_TABLE[market]} VALUES (?)", [(t,) for t in tickers])
    conn.commit()
    conn.close()


def lines(tmp_path, name):
    return [json.loads(line) for line in (tmp_path / "out" / name).read_text(encoding="utf-8").splitlines()]


def test_kr_response_parses_ten_levels():
    book = R.parse_kr(kr_body())
    assert book["depth_levels"] == 10 and len(book["ask_prices"]) == len(book["bid_sizes"]) == 10
    assert (book["ask_prices"][0], book["ask_sizes"][0], book["bid_prices"][9], book["bid_sizes"][9]) == \
        (190900, 1001, 189900, 2010)
    assert (book["total_ask_size"], book["total_bid_size"], book["price"]) == (35751, 29232, 190900)
    assert book["quote_time"] == "100001" and book["market_status"] == "20"
    assert book["volume"] is None and book["trade_value"] is None   # this TR does not carry them


def test_us_response_parses_ten_levels_and_leaves_delay_unknown():
    book = R.parse_us(us_body())
    assert book["depth_levels"] == 10 and book["ask_prices"][0] == 345.51 and book["bid_sizes"][9] == 30
    assert (book["total_ask_size"], book["total_bid_size"], book["price"]) == (230, 256, 345.87)
    assert (book["quote_date"], book["quote_time"], book["feed_symbol"]) == ("20261205", "090000", "DNASAAPL")
    assert "delayed" not in book and book["volume"] is None
    assert R.parse_us(us_body(levels=1))["depth_levels"] == 1       # a 1-level feed is recorded as 1 level


def test_blank_and_missing_fields_become_null_not_zero():
    book = R.parse_kr(kr_body(askp3="", bidp_rsqn2="", total_askp_rsqn="", askp_rsqn10=None))
    assert book["ask_prices"][2] is None and book["bid_sizes"][1] is None and book["ask_sizes"][9] is None
    assert book["total_ask_size"] is None and book["depth_levels"] == 10
    empty = R.parse_kr(SimpleNamespace(output1={}, output2=None))
    assert empty["ask_prices"] == [] and empty["depth_levels"] == 0 and empty["price"] is None
    assert R.parse_kr(kr_body(askp1="0"))["ask_prices"][0] == 0     # a zero KIS sent stays a zero
    assert R._num("1,234") == 1234 and R._num("nan") is None and R._num("-") is None


def test_one_failed_ticker_does_not_stop_the_rest(tmp_path, capsys):
    make_db(tmp_path, "kr", ["005930", "000660"])
    (tmp_path / "trigger_results_morning_20261207.json").write_text(json.dumps({
        "Volume Surge Top": [{"code": "035420"}, {"code": "005930"}], "metadata": {"trade_date": "20261207"}}))
    calls = []

    def fetch(url, tr_id, params):
        calls.append((url, tr_id))
        if params["FID_INPUT_ISCD"] == "000660":
            raise RuntimeError("KIS FHKST01010200 failed")
        return kr_body()

    assert R.run(args("kr", tmp_path), now=KR_OPEN, fetch=fetch, root=tmp_path, pause=lambda _: None) == 0
    rows = lines(tmp_path, "kr_20261207.jsonl")
    assert [(r.get("ticker"), r.get("reason")) for r in rows[:3]] == [
        ("000660", "holding"), ("005930", "holding+candidate"), ("035420", "candidate")]
    assert rows[0]["error"].startswith("RuntimeError") and rows[0]["ask_prices"] is None and rows[0]["price"] is None
    assert rows[1]["error"] is None and rows[1]["depth_levels"] == 10 and rows[1]["delayed"] is None
    assert rows[3] == {**rows[3], "type": "run_summary", "targets": 3, "ok": 2, "failed": 1}
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["failed"] == 1
    assert set(calls) == {R.KR_QUOTE}


def test_us_run_tries_the_cached_exchange_first_and_falls_back(tmp_path):
    make_db(tmp_path, "us", ["AAPL"])
    seen = []

    def fetch(url, tr_id, params):
        seen.append(params["EXCD"])
        return us_body() if params["EXCD"] == "NYS" else SimpleNamespace(
            output1={"last": "", "rsym": ""}, output2={"pask1": "", "pbid1": ""})

    assert R.run(args("us", tmp_path), now=US_OPEN, fetch=fetch, root=tmp_path, pause=lambda _: None) == 0
    row = lines(tmp_path, "us_20261207.jsonl")[0]                    # file is named by the New York date
    assert seen == ["NAS", "NYS"] and row["exchange"] == "NYS" and row["depth_levels"] == 10
    assert R.fetch_book(fetch, "us", "AAPL", "NYSE")["exchange"] == "NYS" and seen[-1] == "NYS"


def test_no_kis_client_records_the_miss_without_per_ticker_retries(tmp_path, monkeypatch):
    make_db(tmp_path, "kr", ["005930", "000660"])
    monkeypatch.setattr(R, "_kis_fetch", lambda: (_ for _ in ()).throw(RuntimeError("KIS client unavailable")))
    assert R.run(args("kr", tmp_path), now=KR_OPEN, root=tmp_path) == 1
    assert lines(tmp_path, "kr_20261207.jsonl") == [{
        "type": "run_summary", "fetched_at": "2026-12-07T10:00:00+09:00", "market": "kr", "targets": 2, "ok": 0,
        "failed": 2, "skipped": 0, "stopped": None, "error": "RuntimeError: KIS client unavailable"}]


def test_outside_the_session_exits_quietly(tmp_path, capsys):
    make_db(tmp_path, "kr", ["005930"])

    def fetch(*_):
        raise AssertionError("no KIS call outside the session")

    for market, moment in (("kr", KR_OPEN.replace(day=6)),                      # Sunday
                           ("kr", KR_OPEN.replace(hour=8)), ("kr", KR_OPEN.replace(hour=16)),
                           ("us", US_OPEN.replace(hour=8)), ("us", US_OPEN.replace(day=6))):
        assert R.run(args(market, tmp_path), now=moment, fetch=fetch, root=tmp_path) == 0
    assert capsys.readouterr().out == "" and not (tmp_path / "out").exists()
    assert R.in_session("kr", KR_OPEN) and R.in_session("us", US_OPEN)


def test_dry_run_lists_targets_without_calling_kis_and_survives_a_missing_db(tmp_path, capsys):
    def fetch(*_):
        raise AssertionError("dry run must not call KIS")

    assert R.run(args("kr", tmp_path, dry_run=True), now=KR_OPEN.replace(day=6), fetch=fetch, root=tmp_path) == 0
    assert json.loads(capsys.readouterr().out)["targets"] == 0      # no DB, no candidate file
    make_db(tmp_path, "kr", ["005930", "000660", "035420"])
    assert R.run(args("kr", tmp_path, dry_run=True, max_tickers=2), now=KR_OPEN, fetch=fetch, root=tmp_path) == 0
    assert capsys.readouterr().out.splitlines()[:2] == ["000660\tholding", "005930\tholding"]
    assert not (tmp_path / "out").exists()


def kr_master(caps):
    import pandas as pd
    return lambda: SimpleNamespace(cap_df=pd.DataFrame({"시가총액": caps}))


def test_kr_universe_follows_holdings_largest_first_and_is_cached_for_the_day(tmp_path):
    make_db(tmp_path, "kr", ["000660"])
    master = kr_master({"005930": 9e14, "000660": 5e14, "035420": 5e11, "111111": 4.99e11, "222222": float("nan")})
    assert R.run(args("kr", tmp_path, universe_limit=600), now=KR_OPEN, fetch=lambda *_: kr_body(), root=tmp_path,
                 pause=lambda _: None, master=master) == 0
    rows = lines(tmp_path, "kr_20261207.jsonl")
    assert [(r["ticker"], r["reason"]) for r in rows[:-1]] == [
        ("000660", "holding"), ("005930", "universe"), ("035420", "universe")]     # below the floor / unknown cap: out
    assert rows[-1] == {**rows[-1], "targets": 3, "ok": 3, "skipped": 0, "stopped": None}
    assert json.loads((tmp_path / "out" / "kr_universe_20261207.json").read_text()) == ["005930", "000660", "035420"]

    def no_download():
        raise AssertionError("the day's list is cached")

    assert R.run(args("kr", tmp_path, universe_limit=1), now=KR_OPEN, fetch=lambda *_: kr_body(), root=tmp_path,
                 pause=lambda _: None, master=no_download) == 0
    assert lines(tmp_path, "kr_20261207.jsonl")[-1]["targets"] == 2             # holding + the largest one


def test_kr_universe_gives_way_on_a_quota_error_and_on_time(tmp_path):
    make_db(tmp_path, "kr", ["000660"])
    master = kr_master({"005930": 9e14, "035420": 8e14, "051910": 7e14})
    calls = []

    def fetch(url, tr_id, params):
        calls.append(params["FID_INPUT_ISCD"])
        if calls[-1] == "005930":
            raise RuntimeError("KIS FHKST01010200 failed: EGW00201 quota")
        return kr_body()

    assert R.run(args("kr", tmp_path, universe_limit=600), now=KR_OPEN, fetch=fetch, root=tmp_path,
                 pause=lambda _: None, master=master) == 0
    assert calls == ["000660", "005930"]
    assert lines(tmp_path, "kr_20261207.jsonl")[-1] == {
        **lines(tmp_path, "kr_20261207.jsonl")[-1], "ok": 1, "failed": 1, "skipped": 2, "stopped": "rate_limit"}

    ticks = iter([0, 0, R.UNIVERSE_BUDGET_SEC + 1])
    assert R.run(args("kr", tmp_path, universe_limit=600), now=KR_OPEN, fetch=lambda *_: kr_body(), root=tmp_path,
                 pause=lambda _: None, master=master, clock=lambda: next(ticks)) == 0
    assert lines(tmp_path, "kr_20261207.jsonl")[-1] == {
        **lines(tmp_path, "kr_20261207.jsonl")[-1], "ok": 2, "skipped": 2, "stopped": "budget"}


def test_universe_is_kr_only_and_an_unavailable_master_keeps_the_rest(tmp_path, capsys):
    def broken():
        raise RuntimeError("master download failed")

    make_db(tmp_path, "kr", ["000660"])
    assert R.run(args("kr", tmp_path, universe_limit=600, dry_run=True), now=KR_OPEN, root=tmp_path, master=broken) == 0
    assert capsys.readouterr().out.splitlines()[0] == "000660\tholding"
    assert R.run(args("kr", tmp_path, universe_limit=600, dry_run=True), now=KR_OPEN, root=tmp_path,
                 master=kr_master({"005930": 9e14})) == 0
    assert capsys.readouterr().out.splitlines()[:2] == ["000660\tholding", "005930\tuniverse"]
    assert not (tmp_path / "out").exists()                                       # a dry run writes nothing
    assert R.run(args("us", tmp_path, universe_limit=600, dry_run=True, db=str(tmp_path / "none.sqlite")),
                 now=KR_OPEN, root=tmp_path, master=broken) == 0
    assert json.loads(capsys.readouterr().out)["targets"] == 0


def test_recorder_uses_quotation_endpoints_only_and_no_order_code():
    tree = ast.parse(Path(R.__file__).read_text(encoding="utf-8"))
    names = {node.attr if isinstance(node, ast.Attribute) else node.id
             for node in ast.walk(tree) if isinstance(node, (ast.Attribute, ast.Name))}
    names |= {alias.name for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
              for alias in node.names}
    # The only "order" identifier is the pure clock classifier; no buy/sell/order call or POST exists.
    assert {name for name in names if re.search(r"buy|sell|order|post", name, re.I)} == {"domestic_order_window"}
    strings = [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)]
    urls = [text for text in strings if text.startswith("/uapi/")]
    assert len(urls) == 2 and all("/quotations/" in url for url in urls)
    assert any("?mode=ro" in text for text in strings)              # holdings are opened read-only
