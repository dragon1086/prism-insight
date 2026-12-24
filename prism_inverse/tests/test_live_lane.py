"""S5 live lane: slot rules, order/fill/reject bookkeeping, runner flag. Fakes only; no KIS."""

from __future__ import annotations

from datetime import date, timedelta

from prism_inverse.adapters.fakes import FakeBroker, FakeEvents, MemoryStore
from prism_inverse.adapters.registry import load_us_inverse, load_us_sectors
from prism_inverse.adapters.sqlite_store import SqliteStore
from prism_inverse.app.live_cycle import LiveResult, kr_product_map, run_live, us_product_map
from prism_inverse.app.signals_cycle import FAMILY_MAP
from prism_inverse.domain.lane import (CLOSED, OPEN, ORDERED_BUY, ORDERED_SELL, REJECTED, KR_LANE, KR_POOL_LANE, US_LANE,
                                       LivePosition, Pool, Product, plan_entries)
from prism_inverse.domain.virtual import PENDING_ENTRY, PENDING_EXIT, VirtualTrade

D = [date(2026, 11, 10) + timedelta(days=i) for i in range(6)]


def _t(fam, day, etf="251340", und="229200", status=PENDING_ENTRY, exit_day=None, reason=None):
    return VirtualTrade(f"{fam}-{day.isoformat()}", fam, etf, und, day, 100.0, status=status,
                        exit_signal_date=exit_day, exit_reason=reason)


def test_rally_fail_family_is_recorded_but_never_ordered():
    """S20 (2026-11-14): KQ_RFAIL is a recorder family only; the live lane has no product for it."""
    assert "KQ_RFAIL" in FAMILY_MAP and "KQ_RFAIL" not in kr_product_map()
    r = run_live("KR", D[0], [_t("KQ_RFAIL", D[0])], kr_product_map(), KR_LANE, [FakeBroker("acct", 1_000_000)], MemoryStore(), FakeEvents())
    assert r.positions == [] and r.actions == []


def _pos(pid, product, status, **kw):
    return LivePosition(pid, "acct", "KR", pid, "KQ_FR", product, status=status, **kw)


def test_plan_entries_caps_slots_dedups_products_and_keeps_priority():
    c = [(_t("KQ_FR", D[0]), Product("251340", -1)), (_t("KQ_X10", D[0]), Product("251340", -1)),
         (_t("K200_SEMI", D[0], "252670", "069500"), Product("252670", -2))]
    key = lambda x: (x[0].underlying, x[0].family)
    assert [x[0].family for x in plan_entries(KR_LANE, [], c, key)] == ["K200_SEMI"]           # KOSPI200 first, one slot
    assert [x[0].family for x in plan_entries(US_LANE, [], c, key)] == ["K200_SEMI", "KQ_FR"]  # same product only once
    held = [_pos("p", "252670", ORDERED_SELL)]                                                   # a pending sell still occupies
    assert [x[0].family for x in plan_entries(KR_LANE, held, c, key)] == []
    assert [x[0].family for x in plan_entries(US_LANE, held, c, key)] == ["KQ_FR"]


def test_kr_live_follows_the_virtual_trade_from_order_to_close():
    store, events, b = MemoryStore(), FakeEvents(), FakeBroker()
    pm = kr_product_map()
    # day 0: two KOSDAQ signals on the same product + nothing else -> one buy order for the full slot
    r = run_live("KR", D[0], [_t("KQ_FR", D[0]), _t("KQ_X10", D[0])], pm, KR_LANE, [b], store, events)
    assert b.orders == [("BUY", "251340", 1_200_000, None, None)]
    (p,) = r.positions
    assert p.status == ORDERED_BUY and p.order_no == "B1" and p.position_id == f"KQ_FR-{D[0]}@acct"
    # same day re-run: nothing ordered twice
    run_live("KR", D[0], [_t("KQ_FR", D[0])], pm, KR_LANE, [b], store, events)
    assert len(b.orders) == 1
    # day 1: filled; a new KOSPI200 signal cannot enter (one position at a time)
    b.holdings["251340"] = (300, 3990.0)
    t1 = _t("KQ_FR", D[0], status=OPEN)
    r = run_live("KR", D[1], [t1, _t("K200_SEMI", D[1], "252670", "069500")], pm, KR_LANE, [b], store, events)
    (p,) = r.positions
    assert (p.status, p.qty, p.entry_price, p.filled) == (OPEN, 300, 3990.0, D[1]) and len(b.orders) == 1
    # day 2: the virtual trade hits its stop -> sell the whole position at the next open
    t2 = _t("KQ_FR", D[0], status=PENDING_EXIT, exit_day=D[2], reason="STOP")
    r = run_live("KR", D[2], [t2], pm, KR_LANE, [b], store, events)
    (p,) = r.positions
    assert p.status == ORDERED_SELL and p.exit_reason == "STOP" and b.orders[-1] == ("SELL", "251340", None, None)
    # day 3: still held (sell not filled) -> sold again; day 4: gone -> CLOSED and the slot takes a new signal
    r = run_live("KR", D[3], [t2], pm, KR_LANE, [b], store, events)
    assert r.positions[0].status == ORDERED_SELL and b.orders[-1][0] == "SELL" and len(b.orders) == 3
    del b.holdings["251340"]
    r = run_live("KR", D[4], [t2, _t("K200_SEMI", D[4], "252670", "069500")], pm, KR_LANE, [b], store, events)
    assert {p.status for p in r.positions} == {CLOSED, ORDERED_BUY} and b.orders[-1][:2] == ("BUY", "252670")
    kinds = [e for e, _ in events.events]
    assert kinds.count("inverse.live_order") == 4 and "inverse.live_fill" in kinds and "inverse.live_exit" in kinds
    assert all(f["attributes"]["live"] is True for _, f in events.events)


def test_after_open_check_records_fills_only_and_never_orders_or_rejects():
    store, events, b = MemoryStore(), FakeEvents(), FakeBroker()
    pm = kr_product_map()
    run_live("KR", D[0], [_t("KQ_X10", D[0])], pm, KR_LANE, [b], store, events)
    # next morning, balance not showing the fill yet: stays ORDERED_BUY (a reject here would orphan a late fill)
    r = run_live("KR", D[1], [], pm, KR_LANE, [b], store, events, confirm_only=True)
    assert r.positions[0].status == ORDERED_BUY and r.actions == ["pending acct 251340 ORDERED_BUY"]
    b.holdings["251340"] = (300, 3990.0)
    r = run_live("KR", D[1], [], pm, KR_LANE, [b], store, events, confirm_only=True)
    (p,) = r.positions
    assert (p.status, p.qty, p.entry_price, p.filled) == (OPEN, 300, 3990.0, D[1]) and r.actions[0].startswith("fill ")
    # an open position without its virtual trade is left alone (no MISSING_TRADE, no sell), and nothing new is bought
    r = run_live("KR", D[2], [_t("K200_SEMI", D[2], "252670", "069500")], pm, KR_LANE, [b], store, events, confirm_only=True)
    assert r.actions == [] and r.positions[0].status == OPEN and r.positions[0].error is None and len(b.orders) == 1
    # sell ordered in the evening, gone from the balance the next morning -> CLOSED
    run_live("KR", D[2], [_t("KQ_X10", D[0], status=PENDING_EXIT, exit_day=D[2], reason="NOPROG")], pm, KR_LANE, [b], store, events)
    del b.holdings["251340"]
    r = run_live("KR", D[3], [], pm, KR_LANE, [b], store, events, confirm_only=True)
    assert r.positions[0].status == CLOSED and r.actions[0].startswith("exit ") and len(b.orders) == 2


def test_rejected_or_unfilled_buys_are_recorded_and_free_the_slot():
    store, events = MemoryStore(), FakeEvents()
    pm = kr_product_map()
    sub = FakeBroker("subscriber", 600_000, reject=frozenset({"252670"}))   # deposit rule refuses the 2x product
    r = run_live("KR", D[0], [_t("K200_SEMI", D[0], "252670", "069500")], pm, KR_LANE, [sub], store, events)
    (p,) = r.positions
    assert p.status == REJECTED and p.error.startswith("BUY_FAILED") and p.closed == D[0]
    r = run_live("KR", D[1], [_t("KQ_FR", D[1])], pm, KR_LANE, [sub], store, events)   # next signal is not blocked
    assert any(p.status == ORDERED_BUY and p.product == "251340" for p in r.positions)
    # an accepted order with no holding the next day is NO_FILL, never silently OPEN
    r = run_live("KR", D[2], [_t("KQ_FR", D[1], status=OPEN)], pm, KR_LANE, [sub], store, events)
    assert [p for p in r.positions if p.product == "251340"][0].status == REJECTED
    # a failed balance query changes nothing (no reject, no sell) and is recorded
    main = FakeBroker("main")
    run_live("KR", D[0], [_t("KQ_FR", D[0])], pm, KR_LANE, [main], store, events)
    main.unavailable = True
    r = run_live("KR", D[1], [_t("KQ_FR", D[0], status=OPEN)], pm, KR_LANE, [main], store, events)
    (p,) = [p for p in r.positions if p.account == "main"]
    assert p.status == ORDERED_BUY and p.error.startswith("HOLDING_UNAVAILABLE") and len(main.orders) == 1


def test_only_validated_kr_families_order_and_a_stuck_position_times_out():
    store, events, b = MemoryStore(), FakeEvents(), FakeBroker()
    pm = kr_product_map()
    assert set(pm) == {"KQ_X10", "KQ_FR", "K200_SEMI"}
    # the record-only families (S4 KQ_F1, S6 drivers) fire -> no order
    r = run_live("KR", D[0], [_t("KQ_F1", D[0]), _t("K200_DRIVER", D[0], "114800", "069500")], pm, KR_LANE, [b], store, events)
    assert b.orders == [] and r.positions == []
    # an OPEN position whose virtual trade is stuck on a missing bar: held until the timeout, then sold anyway
    run_live("KR", D[0], [_t("KQ_FR", D[0])], pm, KR_LANE, [b], store, events)
    b.holdings["251340"] = (300, 3990.0)
    stuck = _t("KQ_FR", D[0], status=PENDING_ENTRY)                       # never advanced: MISSING_ENTRY_BAR every run
    r = run_live("KR", D[1], [stuck], pm, KR_LANE, [b], store, events)
    assert r.positions[0].status == OPEN and len(b.orders) == 1
    late = D[1] + timedelta(days=KR_LANE.timeout_days)
    r = run_live("KR", late, [stuck], pm, KR_LANE, [b], store, events)
    (p,) = r.positions
    assert (p.status, p.exit_reason, b.orders[-1][0]) == (ORDERED_SELL, "LIVE_TIMEOUT", "SELL")
    # a lost trade (not in today's book) is also sold at the timeout, not before
    run_live("KR", D[2], [_t("KQ_X10", D[2])], pm, KR_LANE, [FakeBroker("x")], store, events)
    x = FakeBroker("x"); x.holdings["251340"] = (10, 4000.0)
    for d in (D[3], D[4]):
        r = run_live("KR", d, [], pm, KR_LANE, [x], store, events)
        assert (r.positions[0].status, r.positions[0].error) == (OPEN, "MISSING_TRADE") and not x.orders
    r = run_live("KR", D[3] + timedelta(days=KR_LANE.timeout_days), [], pm, KR_LANE, [x], store, events)
    assert r.positions[0].exit_reason == "LIVE_TIMEOUT"


def test_us_live_splits_the_slot_in_three_and_sizes_minus_three_x_at_two_thirds():
    store, events, b = MemoryStore(), FakeEvents(), FakeBroker("us", 3000.0)
    pm = us_product_map(load_us_inverse())
    fired = [_t(f"US_2BR_{s}", D[0], s, s) for s in ("GDX", "SOXX", "XLE", "XLK", "IGV")]   # IGV has no product
    prices = {"DUST": 37.0, "SOXS": 53.0, "ERY": 9.2, "TECS": None}
    r = run_live("US", D[0], fired, pm, US_LANE, [b], store, events, lambda p: prices.get(p.code))
    buys = [o for o in b.orders if o[0] == "BUY"]
    assert [o[1] for o in buys] == ["DUST", "SOXS", "ERY"]                       # alphabetical sectors, three slots
    assert [round(o[2], 2) for o in buys] == [1000.0, round(1000 * 2 / 3, 2), 1000.0]
    assert buys[1][3:] == ("AMS", 53.0)
    assert {p.product: p.status for p in r.positions} == {"DUST": ORDERED_BUY, "SOXS": ORDERED_BUY, "ERY": ORDERED_BUY}
    # XLK (TECS) was fourth by order and never reached; a missing reference price is a recorded reject
    r = run_live("US", D[1], [_t("US_2BR_XLK", D[1], "XLK", "XLK")] + [_t(f"US_2BR_{s}", D[0], s, s, status=OPEN) for s in ("GDX",)],
                 pm, US_LANE, [FakeBroker("us2", 3000.0)], store, events, lambda p: None)
    assert [p for p in r.positions if p.account == "us2"][0].error == "MISSING_REF_PRICE"


def test_kr_shared_pool_buys_one_slot_per_product_only_while_the_stock_account_has_room(monkeypatch):
    """H-1129 (2026-11-29): the inverse product takes stock-account slots; a full or unreadable account never buys."""
    pm, two = kr_product_map(), lambda d: [_t("KQ_X10", d), _t("K200_SEMI", d, "252670", "069500")]
    b = FakeBroker("acct", 1_000_000); b.used = 6.5                       # room for both: a full slot each, not split
    r = run_live("KR", D[0], two(D[0]), pm, KR_POOL_LANE, [b], MemoryStore(), FakeEvents(), pool=Pool(1.0))
    assert b.orders == [("BUY", "252670", 1_000_000, None, None), ("BUY", "251340", 1_000_000, None, None)]
    assert [p.status for p in r.positions] == [ORDERED_BUY, ORDERED_BUY]
    b = FakeBroker("acct", 1_000_000); b.used = 8.5                       # one slot left: the second order of the run is refused
    r = run_live("KR", D[0], two(D[0]), pm, KR_POOL_LANE, [b], MemoryStore(), FakeEvents(), pool=Pool(1.0))
    assert [o[1] for o in b.orders] == ["252670"]
    assert [(p.status, (p.error or "")[:12]) for p in r.positions] == [(ORDERED_BUY, ""), (REJECTED, "NO_FREE_SLOT")]
    b = FakeBroker("acct", 1_000_000); b.used = 9.5                       # counterexample: a full stock book -> no inverse
    r = run_live("KR", D[0], two(D[0]), pm, KR_POOL_LANE, [b], MemoryStore(), FakeEvents(), pool=Pool(1.0))
    assert b.orders == [] and all(p.status == REJECTED and p.error.startswith("NO_FREE_SLOT") for p in r.positions)
    b = FakeBroker("acct", 1_000_000); b.unavailable = True               # unknown usage is not "free"
    r = run_live("KR", D[0], [_t("KQ_X10", D[0])], pm, KR_POOL_LANE, [b], MemoryStore(), FakeEvents(), pool=Pool(1.0))
    assert b.orders == [] and r.positions[0].error == "SLOT_USAGE_UNKNOWN"
    b = FakeBroker("acct", 1_000_000); b.used = 7.0                       # two slots per product
    run_live("KR", D[0], [_t("KQ_X10", D[0])], pm, KR_POOL_LANE, [b], MemoryStore(), FakeEvents(), pool=Pool(2.0))
    assert b.orders == [("BUY", "251340", 2_000_000, None, None)]
    b = FakeBroker("acct", 1_000_000); b.used = 9.9                       # pool off: the lane's own slot, as before
    run_live("KR", D[0], two(D[0]), pm, KR_LANE, [b], MemoryStore(), FakeEvents())
    assert b.orders == [("BUY", "252670", 1_000_000, None, None)]
    import tools.run_inverse_signals as runner
    for raw, want in (("", 0.0), ("1", 1.0), ("2", 2.0), ("x", 0.0), ("-1", 0.0)):
        monkeypatch.setenv("INVERSE_LANE_POOL_KR", raw); assert runner.pool_slots("KR") == want


def test_us_shared_pool_takes_a_full_slot_per_sector_and_minus_three_x_two_thirds():
    """H-1129 (2026-11-29): with the pool on, each US sector product is a full stock-account slot (not a third)."""
    pm = us_product_map(load_us_inverse()); ref = lambda p: 10.0
    tr = [VirtualTrade(f"US_2BR_{s}-{D[0]}", f"US_2BR_{s}", s, s, D[0], 1.0) for s in ("GDX", "SMH", "SOXX", "XLE")]
    b = FakeBroker("acct", 900.0); b.used = 7.5                           # room for 2.5 slots: -2x 1.0, -2x 1.0, then -3x needs 0.67 -> refused
    r = run_live("US", D[0], tr, pm, US_LANE, [b], MemoryStore(), FakeEvents(), ref, pool=Pool(1.0))
    assert [(o[1], round(o[2])) for o in b.orders] == [("DUST", 900), ("SSG", 900)]
    assert sorted((p.product, p.status, (p.error or "")[:12]) for p in r.positions) == [("DUST", ORDERED_BUY, ""), ("SOXS", REJECTED, "NO_FREE_SLOT"), ("SSG", ORDERED_BUY, "")]
    b = FakeBroker("acct", 900.0)                                         # empty account: three sectors at most, -3x at two thirds
    run_live("US", D[0], tr, pm, US_LANE, [b], MemoryStore(), FakeEvents(), ref, pool=Pool(1.0))
    assert [(o[1], round(o[2])) for o in b.orders] == [("DUST", 900), ("SSG", 900), ("SOXS", 600)]
    b = FakeBroker("acct", 900.0)                                         # pool off: thirds of the lane's own slot, as before
    run_live("US", D[0], tr, pm, US_LANE, [b], MemoryStore(), FakeEvents(), ref)
    assert [(o[1], round(o[2])) for o in b.orders] == [("DUST", 300), ("SSG", 300), ("SOXS", 200)]


def test_us_buy_limit_is_ten_percent_over_the_last_close_and_shares_are_sized_at_that_close():
    from prism_inverse.adapters import kis_broker as kb
    calls = []

    class _T:
        def buy_reserved_order(self, product, limit, buy_amount, exchange, allow_local_queue):
            calls.append((product, limit, round(buy_amount, 2), allow_local_queue)); return {"success": True, "order_no": "1"}
    b = kb.UsBroker.__new__(kb.UsBroker); b.t = _T()
    assert kb.US_LIMIT_PAD == 1.10 and b.buy_next_open("DUST", 1000.0, "AMS", 20.0).ok
    assert calls == [("DUST", 22.0, 1100.0, False)]                       # 1100 / 22 = 50 shares = 1000 / 20


def test_sqlite_live_positions_round_trip(tmp_path):
    store = SqliteStore(tmp_path / "lane.sqlite")
    p = LivePosition("KQ_FR-2026-11-10@acct", "acct", "KR", "KQ_FR-2026-11-10", "KQ_FR", "251340", status=OPEN, qty=3,
                     entry_price=3990.0, opened=D[0], filled=D[1], order_no="B1")
    store.save_live_position(p)
    assert store.live_positions("KR") == [p] and store.live_positions("US") == []
    store.save_live_position(p.__class__(**{**p.__dict__, "status": CLOSED, "closed": D[2]}))
    assert store.live_positions("KR") == []


def test_us_inverse_products_are_in_the_universe_and_liquid_only():
    inv, sectors = load_us_inverse(), load_us_sectors()
    assert set(inv) <= set(sectors) and len(inv) == 9
    assert inv["SOXX"] == Product("SOXS", -3, "AMS") and inv["GDX"].size_factor == 1.0 and inv["SOXX"].size_factor == 2 / 3
    assert "IGV" not in inv and "KRE" not in inv


def test_runner_live_flag_never_orders_in_dry_run_or_off(monkeypatch, capsys):
    from tools import run_inverse_signals as R

    monkeypatch.setenv("INVERSE_LANE_LIVE_MARKETS", "KR,us")
    assert R.live_markets() == {"KR", "US"}
    monkeypatch.delenv("INVERSE_SIGNALS_MODE", raising=False)
    assert R.main(["--market", "kr"]) == 0 and "off" in capsys.readouterr().out        # off: nothing at all
    monkeypatch.setattr(R, "run_live_lane", lambda *a, **k: (_ for _ in ()).throw(AssertionError("ordered in dry-run")))
    monkeypatch.setattr("prism_inverse.adapters.kis_data.KisKrData.daily_bars", lambda self, inst, s, e: [])
    monkeypatch.setattr("prism_inverse.adapters.kis_data.KisKrData.__init__", lambda self, **k: None)
    assert R.main(["--market", "kr", "--dry-run"]) == 0 and "LIVE  skipped" in capsys.readouterr().out


def test_runner_confirm_fills_runs_the_lane_in_confirm_only_mode_and_only_when_live(monkeypatch, capsys):
    from tools import run_inverse_signals as R

    calls, sent = [], []
    monkeypatch.setattr("prism_inverse.adapters.sqlite_store.SqliteStore", lambda: "store")
    monkeypatch.setattr("prism_inverse.adapters.prism_events.PrismEvents", lambda: "events")
    monkeypatch.setattr(R, "run_live_lane", lambda *a, **k: calls.append((a, k)) or LiveResult(actions=["fill acct 251340 OPEN"]))
    monkeypatch.setattr(R, "alert_live_actions", lambda m, d, actions: sent.append(actions))
    monkeypatch.setenv("INVERSE_SIGNALS_MODE", "observe")
    monkeypatch.delenv("INVERSE_LANE_LIVE_MARKETS", raising=False)
    assert R.main(["--market", "kr", "--confirm-fills"]) == 0 and not calls                       # lane off: nothing
    monkeypatch.setenv("INVERSE_LANE_LIVE_MARKETS", "KR")
    assert R.main(["--market", "kr", "--confirm-fills", "--dry-run"]) == 0 and not calls          # dry-run never touches
    assert R.main(["--market", "kr", "--confirm-fills", "--date", "2026-12-24"]) == 0
    ((a, k),) = calls
    assert a[:3] == ("KR", date(2026, 12, 24), []) and k == {"confirm_only": True} and sent == [["fill acct 251340 OPEN"]]
    assert "LIVE  fill acct 251340 OPEN" in capsys.readouterr().out


def test_default_session_date_is_the_market_zone_date():
    from datetime import datetime, timezone

    from tools.run_inverse_signals import default_date

    at_0710_kst = datetime(2026, 11, 10, 22, 10, tzinfo=timezone.utc)      # 2026-11-11 07:10 KST, the US cron slot
    assert default_date("kr", at_0710_kst) == date(2026, 11, 11)
    assert default_date("us", at_0710_kst) == date(2026, 11, 10)          # the US session that just closed
    at_1710_kst = datetime(2026, 11, 11, 8, 10, tzinfo=timezone.utc)
    assert default_date("kr", at_1710_kst) == date(2026, 11, 11) and default_date("us", at_1710_kst) == date(2026, 11, 11)


def test_live_actions_reach_the_maintenance_chat_only_when_the_lane_acted():
    """2026-12-17: a month of broker rejections went unnoticed; every live action now sends one ops alert per run."""
    from tools import run_inverse_signals as R

    sent = []
    store, events, pm = MemoryStore(), FakeEvents(), kr_product_map()
    rej = run_live("KR", D[0], [_t("KQ_FR", D[0])], pm, KR_LANE, [FakeBroker(reject=frozenset({"251340"}))], store, events)
    assert rej.actions[0].startswith("buy_failed acct 251340 REJECTED BUY_FAILED")
    b = FakeBroker()
    r0 = run_live("KR", D[1], [_t("KQ_X10", D[1])], pm, KR_LANE, [b], MemoryStore(), events)
    assert R.alert_live_actions("KR", D[0], rej.actions + r0.actions, send=lambda t: sent.append(t) or True)
    assert sent[0].splitlines() == ["[인버스 레인 KR 2026-11-10] 실계좌 2건",
                                    f"- 매수 주문 실패: {rej.actions[0].partition(' ')[2]}", "- 매수 예약: acct 251340 ORDERED_BUY"]
    s2 = MemoryStore(); run_live("KR", D[1], [_t("KQ_X10", D[1])], pm, KR_LANE, [b], s2, events)
    b.holdings["251340"] = (300, 3990.0)
    assert [a.split()[0] for a in run_live("KR", D[2], [_t("KQ_X10", D[1], status=OPEN)], pm, KR_LANE, [b], s2, events).actions] == ["fill"]
    t = _t("KQ_X10", D[1], status=PENDING_EXIT, exit_day=D[3], reason="STOP")
    assert [a.split()[0] for a in run_live("KR", D[3], [t], pm, KR_LANE, [b], s2, events).actions] == ["sell_ok"]
    del b.holdings["251340"]
    assert [a.split()[0] for a in run_live("KR", D[4], [t], pm, KR_LANE, [b], s2, events).actions] == ["exit"]
    assert not R.alert_live_actions("KR", D[5], [], send=lambda t: sent.append(t) or True) and len(sent) == 1   # quiet day: no message


def test_live_alert_reads_the_maintenance_chat_from_dotenv(monkeypatch, tmp_path):
    """Cron does not source .env: without loading it the alert was only a 'not configured' log line (2026-12-17)."""
    from tools import run_inverse_signals as R
    import prism_core.ops_alert as A

    monkeypatch.delenv("OPS_ALERT_CHAT_ID", raising=False)
    monkeypatch.delenv("OAUTH_ALERT_CHAT_ID", raising=False)
    seen = []
    monkeypatch.setattr("dotenv.load_dotenv", lambda path, override=False: seen.append((path.name, override)) or monkeypatch.setenv("OAUTH_ALERT_CHAT_ID", "x"))
    monkeypatch.setattr(A, "send_ops_alert_sync", lambda text: bool(A._target()[0]))
    assert R.alert_live_actions("US", D[0], ["fill acct DRV OPEN"]) and seen == [(".env", False)]
