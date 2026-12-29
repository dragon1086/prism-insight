"""Position-change messages and signals (2026-10-05).

Telegram add message, ADD / re-entry signal payloads (publish kill switch, primary-account-only),
re-entry labels, and the subscriber's ADD mirroring. Network-free: brokers, publishers and
alerts are fakes; the publish guard stays on unless a test replaces it explicitly.
"""
import asyncio
import importlib
import json
import sqlite3
from types import SimpleNamespace

import pytest

from prism_core import micro_split_live as live
from prism_core import reentry_v3_live as reentry

SUB_MOD = "examples.messaging.gcp_pubsub_subscriber_example"


# ---------------------------------------------------------------- Telegram add message

def test_add_message_is_plain_and_complete_kr_and_us():
    meta = {"scenario_id": "breakout_1", "scenario_type": "breakout", "rationale": "직전 확정 종가 75,000원",
            "trigger_price": 10150, "rail": "ACCELERATION", "acceleration": {"gain_pct": 8.5, "volume_pace": 2.4}}
    ko = live.add_message(market="KR", company_name="삼성전자", ticker="005930", before=0.5, after=0.8, price=10200,
                          average=10050.5, order_status="주문 접수(체결은 별도 확인)", scenario=meta, stop_loss=9300,
                          now="2026-12-29T00:55:07+00:00")
    assert ko == ("📈 추가 매수(비중 확대): 삼성전자(005930)\n비중: 50% → 80% (1슬롯 기준)\n추가 매수가: 10,200원\n"
                  "평균 매수가: 10,050원\n손절가: 9,300원 (손절 시 전량 매도)\n"
                  "근거: 돌파 조건 확인 — 기준 가격 10,150원, 확인 가격 10,200원(12/29 09:55)\n"
                  "가속 구간: 오늘 두 번째 추가 매수 (최초 매수가 대비 +8.5%, 거래량 평소의 2.4배)\n"
                  "주문: 주문 접수(체결은 별도 확인)\n")
    en = live.add_message(market="US", company_name="Nvidia", ticker="NVDA", before=0.35, after=0.6, price=181.2,
                          average=178.4, order_status="주문 접수(체결은 별도 확인)",
                          scenario=dict(meta, trigger_price=180), stop_loss=170, now="2026-12-29T15:05:00+00:00")
    # US is Korean too (the US channel is Korean); only the currency differs.
    assert en == ("📈 추가 매수(비중 확대): Nvidia(NVDA)\n비중: 35% → 60% (1슬롯 기준)\n추가 매수가: $181.20\n"
                  "평균 매수가: $178.40\n손절가: $170.00 (손절 시 전량 매도)\n"
                  "근거: 돌파 조건 확인 — 기준 가격 $180.00, 확인 가격 $181.20(12/29 10:05 뉴욕 시각)\n"
                  "가속 구간: 오늘 두 번째 추가 매수 (최초 매수가 대비 +8.5%, 거래량 평소의 2.4배)\n"
                  "주문: 주문 접수(체결은 별도 확인)\n")
    for text in (ko, en):
        assert "breakout_1" not in text and "초분할" not in text and "Micro-split" not in text
        assert "75,000" not in text  # the plan's text of the session before is never shown


def _why(meta, price=106.0, now="2026-10-06T19:50:00+00:00"):
    text = live.add_message(market="US", company_name="Apple", ticker="AAPL", before=0.4, after=0.65, price=price,
                            average=102.0, order_status="x", scenario=meta, now=now)
    return text.split("평균 매수가: $102.00\n")[1].removesuffix("주문: x\n")


@pytest.mark.parametrize("kind, label", [("breakout", "돌파"), ("pullback_reclaim", "눌림 회복"),
                                         ("new_closing_high", "종가 신고가"), ("acceleration", "가속")])
def test_add_message_shows_the_checked_level_price_and_time_for_every_plan_kind(kind, label):
    meta = {"scenario_type": kind, "trigger_price": 105.5, "rationale": "yesterday's text " * 20}
    checked = "기준 가격 $105.50, 확인 가격 $106.00(10/06 15:50 뉴욕 시각)\n"
    assert _why(meta) == f"근거: {label} 조건 확인 — {checked}"
    # The repeated add of an acceleration session does not check the condition again.
    assert _why(dict(meta, repeat=True)) == f"근거: 오늘 앞서 {label} 조건 확인 — {checked}"
    assert _why(meta, now="t1") == f"근거: {label} 조건 확인 — 기준 가격 $105.50, 확인 가격 $106.00\n"


def test_add_message_of_the_rail_and_late_adds_shows_the_met_level_and_todays_price():
    checked = "(직전 거래일 종가 $106.50), 오늘 확인 가격 $106.00(10/06 15:50 뉴욕 시각)\n"
    rail = {"rail": "RAIL_ADD", "rail_step": 1, "trigger_price": 105.0, "trigger_close": 106.5, "gain_pct": 6.5}
    assert _why(rail) == ("근거: 직전 거래일 최초 매수가 대비 +6.5% 마감, 그 전날 강세장 → 상승 단계 추가 매수 1단계\n"
                          f"기준 가격 $105.00{checked}")
    assert _why(dict(rail, rail="LATE_ADD")) == (
        "근거: 직전 거래일 최초 매수가 대비 +6.5% 마감, 그 전날 강세장 → 크게 오른 종목 추가 매수(1슬롯을 넘는 몫)\n"
        f"기준 가격 $105.00{checked}이 몫은 매수가보다 5% 내려 마감하면 다음 거래일에 이 몫만 매도합니다.\n")


def test_add_order_status_hides_reason_codes():
    assert live.add_order_status({"success": True}, "KR") == "주문 접수(체결은 별도 확인)"
    below = {"success": False, "reason_code": "micro_split_add_below_one_share"}
    assert live.add_order_status(below, "KR") == "1주 미만이라 주문하지 않았습니다(전략 비중에는 반영)"
    assert live.add_order_status(below, "US") == "1주 미만이라 주문하지 않았습니다(전략 비중에는 반영)"
    assert live.add_order_status({"success": False, "reason_code": "kis_rejected"}, "KR") == \
        "주문이 접수되지 않았습니다(전략 비중에는 반영)"


class _Broker:
    calls = []

    def __init__(self, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute_buy(self, **kwargs):
        _Broker.calls.append(kwargs)
        return {"success": True, "status": "submitted"}


def _add_agent(tmp_path, accounts):
    scenario = {"micro_split": live.entry_record(
        plan={"initial_nominal": "0.5", "policy_version": "v3", "plan_hash": "h", "entry_reference": 10000},
        unit_amount=1_000_000, market="KR", entered_at="t0")}
    scenario["micro_split"]["add_plan"] = {"plan_hash": "ph", "status": "ACTIVE", "valid_for": "2026-10-05"}
    conn = sqlite3.connect(tmp_path / "h.sqlite")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE stock_holdings (id INTEGER PRIMARY KEY, ticker TEXT, company_name TEXT, "
                 "account_key TEXT, scenario TEXT, buy_price REAL, stop_loss REAL)")
    conn.execute("INSERT INTO stock_holdings VALUES (7, '005930', '삼성전자', 'acc2', ?, 10000, 9300)",
                 (json.dumps(scenario),))
    conn.commit()
    return SimpleNamespace(conn=conn, cursor=conn.cursor(), db_path=str(tmp_path / "h.sqlite"),
                           account_configs=accounts, _set_active_account=lambda account: None,
                           message_queue=[], _msg_types=[])


def _run_add(agent, monkeypatch):
    from observability import events
    from prism_core import execution_service

    published = []

    async def capture(**kwargs):
        published.append(kwargs)

    monkeypatch.setenv("MICRO_SPLIT_LIVE_ENABLED", "true")
    monkeypatch.setattr(events, "emit_event", lambda *a, **k: None)
    monkeypatch.setattr(execution_service.ExecutionService, "domestic", _Broker, raising=False)
    monkeypatch.setattr(live, "publish_add_signal", capture)
    meta = {"plan_hash": "ph", "scenario_id": "breakout_1", "scenario_type": "breakout", "lens": ["oneil"],
            "session": "2026-10-05", "trigger_price": 10200, "rationale": "r"}
    result = asyncio.run(live.execute_add(
        agent, market="KR", campaign={"position_id": "legacy:KR:7", "account_key": "acc2", "symbol": "005930",
                                      "campaign_id": "c1"},
        decision={"target_allocation": "0.8", "price": 10200, "bar_end": "add-plan:2026-10-05:breakout_1",
                  "add_plan": meta}, now="t1"))
    return result, published


def test_primary_add_is_announced_once_and_published_with_its_fields(tmp_path, monkeypatch):
    agent = _add_agent(tmp_path, [{"account_key": "acc2", "name": "primary"}])
    result, published = _run_add(agent, monkeypatch)
    assert result["announced"] is True and len(agent.message_queue) == 1
    (signal,) = published
    fields = signal["fields"]
    assert (signal["ticker"], signal["company_name"], signal["price"]) == ("005930", "삼성전자", 10200.0)
    assert fields["allocation_before"] == 0.5 and fields["allocation_after"] == 0.8
    assert fields["delta_fraction"] == pytest.approx(0.3) and fields["limit_price"] == 10200.0
    assert fields["market"] == "KR" and fields["position_id"] == "legacy:KR:7" and fields["stop_loss"] == 9300.0
    assert fields["signal_id"] and fields["trade_success"] is True and fields["acceleration"] is False


def test_secondary_account_add_orders_but_sends_no_message_or_signal(tmp_path, monkeypatch):
    agent = _add_agent(tmp_path, [{"account_key": "acc1", "name": "primary"},
                                  {"account_key": "acc2", "name": "secondary"}])
    _Broker.calls.clear()
    result, published = _run_add(agent, monkeypatch)
    assert result["status"] == "EXECUTED" and result["announced"] is False
    assert len(_Broker.calls) == 1 and agent.message_queue == [] and published == []


# ---------------------------------------------------------------- publisher payloads and kill switch

class _Future:
    def result(self):
        return "msg-1"


class _FakeClient:
    def __init__(self):
        self.sent = []

    def publish(self, topic, data):
        self.sent.append(json.loads(data.decode("utf-8")))
        return _Future()

    def xadd(self, stream, message_id, data):
        self.sent.append(json.loads(data["data"]))
        return "1-0"


def _gcp(monkeypatch, *, guard_off):
    gcp = importlib.import_module("messaging.gcp_pubsub_signal_publisher")
    publisher = gcp.SignalPublisher(project_id="p", topic_id="t")
    client = _FakeClient()
    publisher._publisher, publisher._topic_path = client, "projects/p/topics/t"
    monkeypatch.setattr(gcp, "_global_publisher", publisher)
    if guard_off:
        monkeypatch.setattr(gcp, "signal_publishing_disabled", lambda: False)
    return gcp, client


def test_add_signal_payload_and_backward_compatible_type(monkeypatch):
    gcp, client = _gcp(monkeypatch, guard_off=True)
    fields = {"market": "US", "signal_id": "s1", "allocation_before": 0.35, "allocation_after": 0.6,
              "delta_fraction": 0.25, "limit_price": 181.2, "position_id": "legacy:US:3"}
    assert asyncio.run(gcp.publish_add_signal(ticker="NVDA", company_name="Nvidia", price=181.2,
                                              fields=fields)) == "msg-1"
    (sent,) = client.sent
    assert sent["type"] == "ADD" and sent["ticker"] == "NVDA" and sent["price"] == 181.2
    assert {k: sent[k] for k in fields} == fields and "position_fraction" not in sent


def test_redis_add_signal_uses_the_same_payload(monkeypatch):
    redis = importlib.import_module("messaging.redis_signal_publisher")
    publisher = redis.SignalPublisher.__new__(redis.SignalPublisher)
    client = _FakeClient()
    publisher._redis = client
    monkeypatch.setattr(redis, "_global_publisher", publisher)
    monkeypatch.setattr(redis, "signal_publishing_disabled", lambda: False)
    asyncio.run(redis.publish_add_signal(ticker="005930", company_name="삼성전자", price=10200,
                                         fields={"market": "KR", "signal_id": "s2", "delta_fraction": 0.3}))
    assert client.sent[0]["type"] == "ADD" and client.sent[0]["signal_id"] == "s2"


def test_publish_kill_switch_blocks_add_signals(monkeypatch):
    monkeypatch.setenv("PRISM_DISABLE_SIGNAL_PUBLISH", "1")
    gcp, client = _gcp(monkeypatch, guard_off=False)
    assert asyncio.run(gcp.publish_add_signal(ticker="NVDA", company_name="Nvidia", price=1.0,
                                              fields={"signal_id": "s"})) is None
    assert client.sent == []


def test_reentry_buy_is_labelled_and_regular_buys_are_unchanged(monkeypatch):
    gcp, client = _gcp(monkeypatch, guard_off=True)
    base = {"target_price": 12, "stop_loss": 9, "buy_score": 7}
    meta = {"version": "reentry_v3", "signal": "RETEST", "attempt": 2, "max_attempts": 3, "level": 10.5,
            "watch_id": "w"}
    asyncio.run(gcp.publish_buy_signal(ticker="A", company_name="A", price=11, scenario=dict(base, reentry=meta)))
    asyncio.run(gcp.publish_buy_signal(ticker="B", company_name="B", price=11, scenario=dict(base)))
    labelled, regular = client.sent
    assert labelled["entry_kind"] == "REENTRY"
    assert labelled["reentry"] == {"signal": "RETEST", "attempt": 2, "max_attempts": 3, "level": 10.5}
    assert "entry_kind" not in regular and "reentry" not in regular


# ---------------------------------------------------------------- re-entry labels

def _reentry_scenario(market="KR"):
    return {"reentry": {"version": "reentry_v3", "signal": "REBREAK", "attempt_label": "1/3", "attempt": 1,
                        "max_attempts": 3, "level": 11950.0, "level_basis": "primary_support",
                        "source": "STOP_EXIT", "band_level": 11950.0}}


def test_us_reentry_buy_line_is_english_and_kr_stays_korean():
    us = reentry.entry_message_line(_reentry_scenario(), "US")
    assert us == ("🔁 Re-entry Buy (re-break of the reference price, attempt 1/3)\n"
                  "We stopped out of this stock earlier. It moved back above the level it broke out of at the "
                  "first buy ($11,950.00).\n")
    assert reentry.entry_message_line(_reentry_scenario(), "KR").startswith(
        "🔁 재진입 매수 (기준 가격 재돌파 매수, 1/3번째 시도)\n")


def test_reentry_holding_tag_for_portfolio_and_sell_messages():
    scenario = _reentry_scenario()
    assert reentry.holding_tag(scenario, "KR", indent="  ") == "  🔁 재진입 종목 (기준 가격 재돌파 매수, 1/3번째 시도)\n"
    assert reentry.holding_tag(json.dumps(scenario), "US") == \
        "🔁 Re-entry position (re-break of the reference price, attempt 1/3)\n"
    assert reentry.holding_tag(scenario, "US", language="ko").startswith("🔁 재진입 종목")
    assert reentry.holding_tag({}, "KR") == "" and reentry.holding_tag("not json", "KR") == ""
    assert reentry.signal_fields({}) == {}


# ---------------------------------------------------------------- subscriber ADD mirroring

class _Trader:
    def __init__(self, *, held=30, status="HELD", buy_amount=1_000_000, success=True):
        self.held, self.status, self.buy_amount, self.success = held, status, buy_amount, success
        self.buys = []

    def get_holding_quantity_checked(self, ticker):
        return self.status, (None if self.status == "UNKNOWN" else self.held)

    async def async_buy_stock(self, **kwargs):
        self.buys.append(kwargs)
        return {"success": self.success, "message": "ok" if self.success else "rejected"}


class _USTrader(_Trader):
    get_holding_quantity_checked = None

    def get_holding_quantity(self, ticker):
        return self.held


def _context(trader):
    class _Ctx:
        async def __aenter__(self):
            return trader

        async def __aexit__(self, *exc):
            return False

    return lambda market: _Ctx()


def _signal(**overrides):
    signal = {"type": "ADD", "market": "KR", "ticker": "005930", "company_name": "삼성전자", "price": 10000,
              "limit_price": 10000, "signal_id": "sig-1", "allocation_before": 0.3, "allocation_after": 0.8,
              "delta_fraction": 0.5}
    signal.update(overrides)
    return signal


@pytest.fixture
def sub(monkeypatch, tmp_path):
    module = importlib.import_module(SUB_MOD)
    monkeypatch.setenv("SUBSCRIBER_ADD_LEDGER", str(tmp_path / "adds.jsonl"))
    monkeypatch.delenv("SUBSCRIBER_FOLLOW_ADDS", raising=False)
    return module


def _follow(sub, signal, trader=None, *, dry_run=False, market_open=True, alerts=None):
    import logging
    alerts = alerts if alerts is not None else []

    def no_broker(market):
        raise AssertionError("broker must not be touched")

    return asyncio.run(sub.follow_add_signal(
        signal, logging.getLogger("test-sub"), dry_run=dry_run,
        open_trading=_context(trader) if trader else no_broker, alert=alerts.append,
        market_open=lambda market: market_open))


def test_held_ticker_buys_the_delta_of_one_slot_with_a_strict_limit(sub):
    trader = _Trader(held=30)  # 300,000 of a 1,000,000 slot = PRISM's 30%
    result = _follow(sub, _signal(), trader)
    assert result["success"] is True
    assert trader.buys == [{"stock_code": "005930", "buy_amount": 500_000, "limit_price": 10000,
                            "strict_budget": True}]


def test_add_is_capped_at_prism_allocation_and_one_slot(sub):
    alerts = []
    risen = _Trader(held=30)
    _follow(sub, _signal(signal_id="a", limit_price=11000, price=11000), risen)
    assert risen.buys[0]["buy_amount"] == 470_000  # 800,000 target - 330,000 held value
    full = _Trader(held=100)  # legacy full-slot entry already holds more than 80%
    result = _follow(sub, _signal(signal_id="b"), full, alerts=alerts)
    assert result["skipped"] and full.buys == [] and "holding already at PRISM's allocation" in alerts[0]


def test_not_held_or_unknown_holding_never_opens_a_position(sub):
    alerts = []
    flat = _Trader(held=0, status="FLAT")
    assert _follow(sub, _signal(signal_id="c"), flat, alerts=alerts)["skipped"] and flat.buys == []
    unknown = _Trader(status="UNKNOWN")
    assert _follow(sub, _signal(signal_id="d"), unknown, alerts=alerts)["skipped"] and unknown.buys == []
    assert "not held here" in alerts[0] and "holding query failed" in alerts[1]


def test_same_signal_id_never_buys_twice_across_restarts(sub, tmp_path):
    first = _Trader()
    _follow(sub, _signal(), first)
    importlib.reload(sub)  # a restarted process only has the ledger file
    second = _Trader()
    result = _follow(sub, _signal(), second)
    assert result == {"success": True, "skipped": True, "message": "duplicate signal"} and second.buys == []
    phases = [json.loads(line)["phase"] for line in (tmp_path / "adds.jsonl").read_text().splitlines()]
    assert phases == ["claimed", "result"]


def test_failed_add_is_alerted_and_not_retried(sub):
    alerts = []
    _follow(sub, _signal(signal_id="e"), _Trader(success=False), alerts=alerts)
    assert alerts and alerts[0].startswith("❌ [ADD_FAILED]")
    again = _Trader()
    assert _follow(sub, _signal(signal_id="e"), again)["message"] == "duplicate signal" and again.buys == []


def test_kill_switch_dry_run_market_hours_and_bad_payloads_place_no_order(sub, monkeypatch, tmp_path):
    alerts = []
    assert _follow(sub, _signal(signal_id="f"), dry_run=True)["message"] == "dry-run"
    assert _follow(sub, _signal(signal_id="g"), market_open=False, alerts=alerts)["skipped"]
    assert "outside regular market hours" in alerts[-1]
    for bad in (_signal(signal_id=""), _signal(signal_id="h", allocation_after=1.2, delta_fraction=0.9),
                _signal(signal_id="i", delta_fraction=0.1)):
        assert _follow(sub, bad, alerts=alerts)["skipped"]
    monkeypatch.setenv("SUBSCRIBER_FOLLOW_ADDS", "false")
    before = len(alerts)
    assert _follow(sub, _signal(signal_id="j"))["message"] == "SUBSCRIBER_FOLLOW_ADDS is off"
    assert len(alerts) == before and not (tmp_path / "adds.jsonl").exists()


def test_us_add_uses_cents_and_the_plain_holding_query(sub):
    trader = _USTrader(held=2, buy_amount=1000.0)  # 2 x $150 = 30% of a $1,000 slot
    _follow(sub, _signal(market="US", ticker="NVDA", signal_id="k", limit_price=150.0, price=150.0,
                         delta_fraction=0.25, allocation_after=0.55), trader)
    assert trader.buys == [{"ticker": "NVDA", "buy_amount": 250.0, "limit_price": 150.0, "strict_budget": True}]


def test_plan_add_amount_edges(sub):
    assert sub.plan_add_amount(unit_amount=0, allocation_after=0.8, held_quantity=1, price=10)[0] == 0
    assert sub.plan_add_amount(unit_amount=1000.0, allocation_after=1.0, held_quantity=1,
                               price=10, market="US") == (990.0, None)
    assert sub._position_fraction({}) == 1.0  # old BUY signals without the field stay a full slot


def test_add_fills_the_gap_to_the_allocation_not_only_the_delta(sub):
    # 2026-11-14 JNJ: entry 0.8 x $1,000 bought 2 x $284.55; the 0.8 -> 0.9 add ($100) was below one
    # share, so the rounding gap never closed. The gap to $900 ($324.94) buys one more share.
    assert sub.plan_add_amount(unit_amount=1000.0, allocation_after=0.9, held_quantity=2,
                               price=287.53, market="US") == (324.94, None)
    # AAPL: 2 x $360 = $720 of $900; one more share ($1,080) would pass the allocation -> no order.
    amount, why = sub.plan_add_amount(unit_amount=1000.0, allocation_after=0.9, held_quantity=2,
                                      price=360.0, market="US")
    assert amount == 0 and "already at PRISM's allocation" in why


# ---------------------------------------------------------------- pyramid rows (2026-11-08)

def test_pyramid_row_add_targets_the_ticker_total(sub):
    # PRISM holds row 1 (1.0 slot) + row 2 (0.4 -> 0.6). We hold 140 shares = 1.4 slots: the row's own
    # 0.6 target looked filled and every pyramid-row add was skipped; the ticker total (1.6) is not.
    trader = _Trader(held=140)
    signal = _signal(signal_id="p1", allocation_before=0.4, allocation_after=0.6, delta_fraction=0.2,
                     ticker_allocation_before=1.4, ticker_allocation_after=1.6, ticker_rows=2)
    assert _follow(sub, signal, trader)["success"] is True
    assert trader.buys[0]["buy_amount"] == 200_000


def test_invalid_or_missing_ticker_totals_fall_back_to_the_row(sub):
    assert sub._ticker_target({}, 0.6) == (0.6, 1)
    assert sub._ticker_target({"ticker_allocation_after": 4.5, "ticker_rows": 4}, 0.6) == (0.6, 1)
    assert sub._ticker_target({"ticker_allocation_after": 0.5, "ticker_rows": 2}, 0.6) == (0.6, 1)
    assert sub._ticker_target({"ticker_allocation_after": "1.6", "ticker_rows": "2"}, 0.6) == (1.6, 2)
    alerts = []
    full = _Trader(held=140)
    result = _follow(sub, _signal(signal_id="p2", allocation_before=0.4, allocation_after=0.6, delta_fraction=0.2),
                     full, alerts=alerts)
    assert result["skipped"] and full.buys == []      # an older signal keeps the old, safe behaviour
    # never above the rows PRISM holds, even if the total says more
    assert sub.plan_add_amount(unit_amount=1000, allocation_after=3.5, held_quantity=290,
                               price=10, slot_rows=3) == (100, None)     # 3 slots - 2,900 held


def test_trim_sells_the_fraction_once_and_never_everything(sub, tmp_path):
    import logging
    calls = []

    async def sell(ticker, company_name, logger, **kwargs):
        calls.append((ticker, kwargs))
        return {"success": True}

    def follow(signal, **kwargs):
        return asyncio.run(sub.follow_trim_signal(signal, logging.getLogger("test-sub"), sell=sell,
                                                  market_open=kwargs.pop("market_open", lambda market: True),
                                                  ledger_path=tmp_path / "adds.jsonl", **kwargs))

    trim = {"type": "TRIM", "market": "US", "ticker": "NVDA", "company_name": "NVIDIA", "price": 500.0,
            "signal_id": "trim-1", "sell_fraction": 0.2}
    for bad in (dict(trim, sell_fraction=None), dict(trim, sell_fraction=1.0), dict(trim, signal_id="")):
        assert follow(bad)["skipped"] is True                       # no usable fraction or id: never a full sell
    assert follow(trim, market_open=lambda market: False)["skipped"] is True
    assert follow(trim, dry_run=True)["skipped"] is True and calls == []
    assert follow(trim) == {"success": True}
    assert calls == [("NVDA", {"sell_denominator": 2, "limit_price": 500.0, "sell_fraction": 0.2})]
    assert follow(trim)["message"] == "duplicate signal" and len(calls) == 1


def test_above_slot_add_buys_the_delta_and_its_trim_needs_that_add(sub, tmp_path):
    import logging
    late = _signal(signal_id="late-1", allocation_before=1.0, allocation_after=1.3, delta_fraction=0.3,
                   limit_price=12000, price=12000)
    alerts = []
    assert _follow(sub, late, _Trader(held=100), alerts=alerts)["skipped"] and "out of range" in alerts[0]  # unmarked
    late["above_slot"] = True
    assert _follow(sub, dict(late, signal_id="x", allocation_after=1.6, delta_fraction=0.6), _Trader(held=100),
                   alerts=alerts)["skipped"]                             # never over one and a half slots
    trader = _Trader(held=100)  # a full slot worth 1,200,000 today: a gap to 130% would buy only 100,000
    assert _follow(sub, late, trader)["success"] is True
    assert trader.buys == [{"stock_code": "005930", "buy_amount": 300_000, "limit_price": 12000,
                            "strict_budget": True}]
    small = _Trader(held=100, buy_amount=30_000)
    assert _follow(sub, dict(late, signal_id="late-2"), small, alerts=alerts)["skipped"] and small.buys == []
    calls = []

    async def sell(ticker, company_name, logger, **kwargs):
        calls.append(kwargs["sell_fraction"])
        return {"success": True}

    def trim(**fields):
        signal = {"type": "TRIM", "market": "KR", "ticker": "005930", "company_name": "삼성전자", "price": 11000,
                  "sell_fraction": 0.2, **fields}
        return asyncio.run(sub.follow_trim_signal(signal, logging.getLogger("test-sub"), sell=sell,
                                                  market_open=lambda market: True))

    assert trim(signal_id="t-none", add_signal_id="never-seen")["skipped"]  # that ADD was not bought here
    assert trim(signal_id="t-skip", add_signal_id="late-2")["skipped"] and calls == []  # nor the skipped one
    assert trim(signal_id="t-late", add_signal_id="late-1") == {"success": True} and calls == [0.2]


def test_partial_sell_uses_the_exact_fraction_when_sent(sub):
    assert sub.partial_sell_quantity(10, 2, 0.6) == 6       # PRISM sold 6 of 10: we sell 60%, not 1/2
    assert sub.partial_sell_quantity(10, 2, None) == 5      # older signal: denominator
    assert sub.partial_sell_quantity(3, 2, 0.3) == 0        # below one share: kept for the final sweep
    assert sub._sell_fraction({"sell_fraction": 1.0}) is None and sub._sell_fraction({"sell_fraction": "0.25"}) == 0.25


def test_add_signal_carries_the_ticker_total_of_pyramid_rows(tmp_path, monkeypatch):
    agent = _add_agent(tmp_path, [{"account_key": "acc2", "name": "primary"}])
    agent.conn.execute("INSERT INTO stock_holdings VALUES (3, '005930', '삼성전자', 'acc2', '{}', 9000, 8500)")
    agent.conn.commit()                                     # an earlier legacy row = 1.0 slot
    _, (signal,) = _run_add(agent, monkeypatch)
    fields = signal["fields"]
    assert (fields["ticker_allocation_before"], fields["ticker_allocation_after"], fields["ticker_rows"]) == (
        1.5, 1.8, 2)
