"""Display of the live lane: channel messages, the portfolio block, the read-only view (no network, no orders)."""
from __future__ import annotations

import sqlite3
from datetime import date, timedelta

from prism_inverse.adapters.fakes import FakeBroker, FakeEvents, MemoryStore
from prism_inverse.adapters.sqlite_store import SqliteStore, live_rows
from prism_inverse.app.display import lane_view, mark, portfolio_block, trade_messages
from prism_inverse.app.live_cycle import kr_product_map, run_live
from prism_inverse.domain.lane import CLOSED, KR_LANE, KR_POOL_LANE, LivePosition, OPEN, ORDERED_BUY, Pool
from prism_inverse.domain.virtual import PENDING_ENTRY, PENDING_EXIT, VirtualTrade

D = [date(2026, 12, 23) + timedelta(days=i) for i in range(6)]


def _t(day, status=PENDING_ENTRY, exit_day=None, reason=None):
    return VirtualTrade(f"KQ_X10-{day}", "KQ_X10", "251340", "229200", day, 100.0, status=status,
                        exit_signal_date=exit_day, exit_reason=reason)


def test_one_trade_gives_four_channel_messages_and_the_other_account_gives_none():
    store, events = MemoryStore(), FakeEvents()
    a, b = FakeBroker("first"), FakeBroker("second")
    pm, run = kr_product_map(), lambda day, trades, **k: run_live("KR", day, trades, pm, KR_POOL_LANE, [a, b], store, events,
                                                                 pool=Pool(1, 15), **k)
    r = run(D[0], [_t(D[0])])
    (m,) = trade_messages("KR", D[0], r.changes, r.primary)
    assert m.startswith("🔻 인버스 매수 예약: KODEX 코스닥150선물인버스(251340)") and "신호: 코스닥 10일선 이탈" in m
    assert "비중 1칸" in m and "최대 10거래일" in m
    for x in (a, b):
        x.holdings["251340"] = (300, 4000.0)
    r = run(D[1], [], confirm_only=True)
    assert trade_messages("KR", D[1], r.changes, r.primary) == ["✅ 인버스 매수 체결: KODEX 코스닥150선물인버스(251340)\n체결가: 4,000원"]
    r = run(D[3], [_t(D[0], PENDING_EXIT, D[3], "NOPROG")])
    (m,) = trade_messages("KR", D[3], r.changes, r.primary)
    assert m.startswith("🔺 인버스 매도 예약") and "사유: 3일째에도 이익이 아님" in m and "매수가: 4,000원 · 보유 2일" in m
    for x in (a, b):
        del x.holdings["251340"]
    r = run(D[4], [], confirm_only=True, open_price=lambda code, day: 3900.0)
    (m,) = trade_messages("KR", D[4], r.changes, r.primary)
    assert "매수가 4,000원 → 매도가 3,900원(시가 기준)" in m and "수익률: -2.50% · 보유 3일" in m
    (p,) = [p for p in r.positions if p.account == "first"]
    assert (p.status, p.exit_price, round(p.ret, 4), p.slots) == (CLOSED, 3900.0, -0.025, 1)


def test_a_refused_buy_is_said_in_plain_words_and_an_unknown_exit_price_stays_unknown():
    p = LivePosition("x@first", "first", "KR", "x", "KQ_FR", "251340", status="REJECTED", error="NO_FREE_SLOT: used=15.00")
    assert trade_messages("KR", D[0], [("reject", p), ("unreconciled", p)], "first") == [
        "⚠️ 인버스 매수 미체결: KODEX 코스닥150선물인버스(251340)\n사유: 계좌에 빈 칸이 없습니다"]
    q = LivePosition("y@first", "first", "US", "y", "US_2BR_XLF", "FAZ", status=CLOSED, entry_price=10.0, filled=D[0],
                     exit_reason="STOP")
    (m,) = trade_messages("US", D[2], [("exit", q)], "first")
    assert "FAZ(XLF 업종 인버스)" in m and "매수가 $10.00 → 매도가 확인 안 됨" in m and "수익률: 확인 안 됨" in m


def test_view_reads_the_ledger_read_only_and_the_block_shows_inverse_apart_and_combined(tmp_path):
    path = tmp_path / "lane.sqlite"
    assert lane_view("KR", live_rows("KR", path))["open"] == [] and portfolio_block(lane_view("KR", live_rows("KR", path)), 5) == ""   # no database, no block
    store = SqliteStore(path)
    row = dict(account="first", market="KR", family="KQ_X10", product="251340")
    store.save_live_position(LivePosition("a@first", trade_id="a", status=CLOSED, entry_price=4000.0, filled=D[0], closed=D[2],
                                          exit_price=4200.0, ret=0.05, exit_reason="TARGET", opened=D[0], **row))
    store.save_live_position(LivePosition("b@first", trade_id="b", status=CLOSED, entry_price=4000.0, filled=D[1], closed=D[3],
                                          exit_reason="STOP", opened=D[1], **row))                       # exit price unknown
    store.save_live_position(LivePosition("c@first", trade_id="c", status=OPEN, entry_price=4000.0, filled=D[3], opened=D[2],
                                          slots=1.0, **row))
    store.save_live_position(LivePosition("c@second", trade_id="c", status=OPEN, entry_price=4010.0, filled=D[3], opened=D[2],
                                          **{**row, "account": "second"}))                             # same trade, other account
    store.save_live_position(LivePosition("d@first", trade_id="d", status="REJECTED", opened=D[3], closed=D[3], **row))
    view = mark(lane_view("KR", live_rows("KR", path), today=D[5]), {"251340": 4100.0})
    assert [o["status"] for o in view["open"]] == [OPEN] and view["open"][0]["days"] == 2 and round(view["open"][0]["ret"], 4) == 0.025
    assert [c["ret"] for c in view["closed"]] == [0.05, None] and view["stats"]["trades"] == 1 and view["stats"]["unknown"] == 1
    text = portfolio_block(view, 5, stock_trades=9, stock_wins=4)
    assert "🔻 인버스 (별도 장부):" in text and "- KODEX 코스닥150선물인버스(251340) · 보유 중 · 1칸" in text
    assert "매수가: 4,000원 / 현재가: 4,100원" in text and "수익률: +2.50% / 보유기간: 2일" in text
    assert "- 청산 1건 · 승률 100% · 평균 수익 +5.00%" in text and "- 수익률 확인 안 된 청산 1건" in text
    assert "- 보유: 주식 5종목 + 인버스 1종목 = 6종목" in text and "주식 9건 + 인버스 1건 = 10건 · 승률 50.00%" in text
    assert mark(lane_view("KR", live_rows("KR", path), today=D[5]), {})["open"][0]["current_price"] is None             # no price: unknown, not 0


def test_a_ledger_from_before_the_display_columns_is_upgraded_and_still_readable(tmp_path):
    path = tmp_path / "old.sqlite"
    with sqlite3.connect(path) as db:
        db.executescript(
            "CREATE TABLE schema_version (version INTEGER NOT NULL); INSERT INTO schema_version VALUES (3);"
            "CREATE TABLE inv_live_positions (position_id TEXT PRIMARY KEY, account TEXT, market TEXT, trade_id TEXT, family TEXT,"
            " product TEXT, status TEXT, qty INTEGER, entry_price REAL, opened TEXT, filled TEXT, order_no TEXT, exit_reason TEXT,"
            " exit_ordered TEXT, exit_order_no TEXT, closed TEXT, error TEXT, updated_at TEXT);"
            "INSERT INTO inv_live_positions (position_id, account, market, trade_id, family, product, status, opened)"
            " VALUES ('k@first', 'first', 'KR', 'k', 'KQ_X10', '251340', 'ORDERED_BUY', '2026-12-23');")
    assert lane_view("KR", live_rows("KR", path))["open"][0]["status_label"] == "매수 예약(체결 확인 전)"     # readable before the upgrade
    (p,) = SqliteStore(path).live_positions("KR")
    assert (p.status, p.exit_price, p.ret, p.slots) == (ORDERED_BUY, None, None, None)


def test_channel_is_off_by_default_and_when_on_the_maintenance_chat_keeps_only_what_the_channel_did_not_carry(monkeypatch):
    from prism_inverse.app.live_cycle import LiveResult
    from tools import run_inverse_signals as R

    p = LivePosition("k@first", "first", "KR", "k", "KQ_X10", "251340", status=ORDERED_BUY, opened=D[0], slots=1.0)
    res = LiveResult(actions=["buy_ok first 251340 ORDERED_BUY", "buy_ok second 251340 ORDERED_BUY", "unreconciled first 114800 OPEN"],
                     changes=[("buy_ok", p)], primary="first")
    posted, alerted = [], []
    monkeypatch.setattr(R, "publish_channel", lambda market, messages: posted.append(messages) or True)
    monkeypatch.setattr(R, "alert_live_actions", lambda market, day, actions: alerted.append(actions))
    monkeypatch.delenv("INVERSE_LANE_CHANNEL", raising=False)
    R.report_live("KR", D[0], res)
    assert posted == [] and alerted == [res.actions]                       # off: exactly as before
    monkeypatch.setenv("INVERSE_LANE_CHANNEL", "1")
    R.report_live("KR", D[0], res)
    assert len(posted[0]) == 1 and posted[0][0].startswith("🔻 인버스 매수 예약")
    assert alerted[1] == ["buy_ok second 251340 ORDERED_BUY", "unreconciled first 114800 OPEN"]
    monkeypatch.setattr(R, "publish_channel", lambda market, messages: False)   # a failed post falls back to the full alert
    R.report_live("KR", D[0], res)
    assert alerted[2] == res.actions
    monkeypatch.undo()
    assert R.publish_channel("KR", []) is False                              # nothing to say: the agent is never built


def test_channel_post_runs_in_its_own_process_and_reports_delivery(monkeypatch, capsys):
    import io
    import json
    import subprocess
    import types

    from tools import run_inverse_signals as R

    calls = []

    def run(cmd, **kw):
        calls.append((cmd, kw))
        return types.SimpleNamespace(returncode=0 if len(calls) == 1 else 1)

    monkeypatch.setattr(subprocess, "run", run)
    assert R.publish_channel("US", ["a", "b"]) is True and R.publish_channel("US", ["a"]) is False
    cmd, kw = calls[0]
    assert cmd[-3:] == ["--market", "us", "--post-channel"] and json.loads(kw["input"]) == ["a", "b"]
    assert "CHANNEL sent (2)" in capsys.readouterr().out
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("no interpreter")))
    assert R.publish_channel("KR", ["a"]) is False                           # never raises into the lane's run

    posted = []                                                              # the child: stdin list -> post, 0 = delivered
    monkeypatch.setattr(R, "post_channel", lambda market, messages, dry: posted.append((market, messages, dry)) or 0)
    monkeypatch.setattr("sys.stdin", io.StringIO('["x"]'))
    assert R.main(["--market", "us", "--post-channel", "--dry-run"]) == 0 and posted == [("US", ["x"], True)]


def test_portfolio_text_quotes_only_filled_rows_and_survives_a_failed_quote(tmp_path):
    import asyncio

    from prism_inverse.adapters.portfolio_view import dashboard_block, portfolio_text

    path, asked = tmp_path / "lane.sqlite", []
    store = SqliteStore(path)
    row = dict(account="first", market="US", opened=D[0])
    store.save_live_position(LivePosition("a@first", trade_id="a", family="US_2BR_XLF", product="FAZ", status=OPEN,
                                          entry_price=10.0, filled=D[1], **row))
    store.save_live_position(LivePosition("b@first", trade_id="b", family="US_2BR_IYR", product="DRV", status=ORDERED_BUY, **row))

    async def quote(code):
        asked.append(code)
        return 11.0

    async def broken(code):
        raise RuntimeError("quote down")

    text = asyncio.run(portfolio_text("US", quote, 3, path=path))
    assert asked == ["FAZ"] and "현재가: $11.00" in text and "수익률: +10.00%" in text       # the unfilled order is not quoted
    assert "- DRV(IYR 업종 인버스) · 매수 예약(체결 확인 전)" in text and "주식 3종목 + 인버스 2종목 = 5종목" in text
    assert "청산 매매" not in text                                                          # no closed inverse trade yet
    assert "현재가: 확인 안 됨" in asyncio.run(portfolio_text("US", broken, 3, path=path))
    assert asyncio.run(portfolio_text("KR", quote, 3, path=path)) == ""                     # the other market has no history
    quoted = []
    block = dashboard_block("US", lambda code: quoted.append(code) or 9.0, path=path)
    assert quoted == ["FAZ"] and block["open"][0]["ret"] == 9.0 / 10.0 - 1 and block["stats"]["trades"] == 0


def test_export_writes_the_display_view_without_account_quantity_or_amount(monkeypatch, tmp_path, capsys):
    import json

    from prism_inverse.domain.models import Bar
    from tools import run_inverse_signals as R

    rows = [dict(position_id="k@first", account="first", market="KR", trade_id="k", family="KQ_X10", product="251340",
                 status=OPEN, qty=303, entry_price=4000.0, opened="2026-12-23", filled="2026-12-24", slots=1.0)]
    monkeypatch.setattr("prism_inverse.adapters.portfolio_view.live_rows", lambda market, path: rows if market == "KR" else [])
    monkeypatch.setattr(R, "product_bars", lambda market, code, day: [Bar(D[1], 4000.0, 4100.0, 3990.0, 4080.0)])
    out = tmp_path / "inverse_lane_kr.json"
    R.export_view("KR", D[1], out)
    view = json.loads(out.read_text(encoding="utf-8"))
    assert view["as_of"] == "2026-12-24" and view["generated_at"] and view["open"][0]["current_price"] == 4080.0
    assert round(view["open"][0]["ret"], 4) == 0.02 and view["open"][0]["label"] == "KODEX 코스닥150선물인버스(251340)"
    assert not {"account", "qty", "position_id", "order_no"} & set(view["open"][0]) and "EXPORT" in capsys.readouterr().out
    monkeypatch.setattr(R, "product_bars", lambda market, code, day: [])                 # no bar: the price stays unknown
    R.export_view("KR", D[1], out)
    assert json.loads(out.read_text(encoding="utf-8"))["open"][0]["current_price"] is None
