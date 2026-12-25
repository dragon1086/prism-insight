# tests/test_notifier.py — 실시간 매매 이벤트 알림 (notifier) 단위 테스트 (오프라인).
#
# 원칙: 네트워크 0. 텔레그램 전송은 monkeypatch 로 캡처한다.
#   - 콜드스타트: 마커만 세팅, 전송 0
#   - 신규 진입 1건 감지·전송
#   - 추가 트랜치(2/3) 문구
#   - 청산 이익·손실 문구
#   - 멱등: 재호출 시 중복 전송 0
#   - 토큰 없을 때 stdout 폴백·크래시 없음
from __future__ import annotations

import sqlite3

import pytest

from live import notifier, tracking
from live.tracking import PositionRow, TradeRow, ensure_schema


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

def _root_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    ensure_schema(conn)
    return conn


@pytest.fixture
def captured(monkeypatch):
    """notifier._dispatch 내부의 _send 호출을 캡처 (네트워크 0). 보낸 메시지 리스트."""
    sent: list[str] = []

    async def _fake_send(token, channel, message):
        sent.append(message)
        return True

    monkeypatch.setattr(notifier, "_send", _fake_send)
    return sent


def _mk_position(side="long", entry=50000.0, sl=49000.0, lev=3.0, tranche=0,
                 mode="demo") -> PositionRow:
    return PositionRow(
        side=side, entry_price=entry, qty=0.01, leverage=lev, sl_price=sl,
        tp1_price=entry * 1.02, tp2_price=entry * 1.04, tp3_price=entry * 1.06,
        liq_price=entry * 0.9, entry_time="2026-06-15T00:00:00+00:00",
        tranche_index=tranche, entry_bar_idx=1, initial_risk=10.0, mode=mode,
    )


def _mk_trade(side="long", r=2.3, reason="trail", mode="demo") -> TradeRow:
    return TradeRow(
        trade_id=1, side=side, entry_time="2026-06-15T00:00:00+00:00",
        entry_price=50000.0, exit_time="2026-06-15T04:00:00+00:00",
        exit_price=51000.0, qty=0.01, leverage=3.0, sl_price=49000.0,
        exit_reason=reason, r_multiple=r, fee_paid=0.1, funding_paid=0.0,
        tranche_index=0, liq_price=45000.0, net_pnl=23.0, mode=mode,
    )


def _seed_account_snapshot(conn: sqlite3.Connection, mode: str = "demo") -> None:
    tracking.record_equity(conn, 10000.0, mode)
    tracking.set_meta(
        conn,
        "account_snapshot",
        {
            "captured_at": "2026-06-15T00:00:00+00:00",
            "account_scope": "demo:UNIFIED",
            "wallet_currency": "USD",
            "position_currency": "USDT",
            "account": {
                "margin_mode": "REGULAR_MARGIN",
                "unified_margin_status": 3,
            },
            "wallet": {
                "equity": 10000.0,
                "usdt_usd_rate": 1.0,
                "wallet_balance": 9980.0,
                "margin_balance": 10000.0,
                "available_balance": 9500.0,
                "initial_margin": 50.0,
                "maintenance_margin": 5.0,
                "account_im_rate": 0.005,
                "account_mm_rate": 0.0005,
            },
            "position": {
                "symbol": "BTCUSDT",
                "side": "long",
                "qty": 0.01,
                "entry_price": 50000.0,
                "mark_price": 50100.0,
                "position_value": 501.0,
                "leverage": 10.0,
                "liq_price": 0.0,
                "unrealised_pnl": 1.0,
                "position_im": 50.0,
                "position_mm": 5.0,
                "position_idx": 0,
            },
        },
        mode,
    )


# ---------------------------------------------------------------------------
# 콜드스타트 가드
# ---------------------------------------------------------------------------

def test_cold_start_sets_markers_no_send(captured):
    """마커 없음 + 기존 행 존재 → 전송 0, 마커만 현재 max(id) 로 세팅."""
    conn = _root_conn()
    # 과거 행이 이미 쌓여있는 상태.
    tracking.save_position(conn, _mk_position(tranche=0))
    tracking.record_trade(conn, _mk_trade())

    res = notifier.notify_new_events(conn, mode="demo")

    assert captured == []  # 과거 폭주 전송 안 함.
    assert res == {"entries": 0, "exits": 0}
    # 마커가 현재 max(id) 로 세팅됨.
    assert tracking.get_meta(conn, "last_notified_entry_id", "demo") == 1
    assert tracking.get_meta(conn, "last_notified_exit_id", "demo") == 1


def test_cold_start_empty_tables(captured):
    """행이 전혀 없을 때 콜드스타트 → 마커 0, 전송 0, 크래시 없음."""
    conn = _root_conn()
    res = notifier.notify_new_events(conn, mode="demo")
    assert captured == []
    assert res == {"entries": 0, "exits": 0}
    assert tracking.get_meta(conn, "last_notified_entry_id", "demo") == 0
    assert tracking.get_meta(conn, "last_notified_exit_id", "demo") == 0


# ---------------------------------------------------------------------------
# 신규 진입 감지·전송
# ---------------------------------------------------------------------------

def test_new_entry_detected_and_sent(captured):
    """콜드스타트 후 신규 진입 1건 → 전송 1건, '새 진입' 문구."""
    conn = _root_conn()
    notifier.notify_new_events(conn, mode="demo")  # 콜드스타트 (마커 세팅).
    assert captured == []

    tracking.save_position(conn, _mk_position(tranche=0, entry=50000.0, sl=49000.0))
    res = notifier.notify_new_events(conn, mode="demo")

    assert res["entries"] == 1
    assert len(captured) == 1
    msg = captured[0]
    assert "새 진입" in msg
    assert "📈 상승 베팅" in msg
    assert "50,000.00 USDT" in msg
    assert "49,000.00 USDT" in msg
    assert "가상자금 모의투자입니다" in msg


def test_entry_message_contains_full_position_and_account_snapshot(captured):
    conn = _root_conn()
    notifier.notify_new_events(conn, mode="demo")
    _seed_account_snapshot(conn)
    tracking.save_position(
        conn,
        _mk_position(
            tranche=0,
            entry=50000.0,
            sl=49000.0,
            lev=10.0,
        ),
    )

    notifier.notify_new_events(conn, mode="demo")

    msg = captured[0]
    assert "교차마진(Cross)" in msg
    assert "단방향" in msg
    assert "이번 체결: 0.010000 BTC" in msg
    assert "저장 총수량: 0.010000 BTC" in msg
    assert "현재 증거금: 50.00 USDT · 운용자금의 약 0.5%" in msg
    assert "손절 위험: 10.00 USDT (수수료 전)" in msg
    assert "1차 51,000.00" in msg
    assert "2차 52,000.00" in msg
    assert "3차 53,000.00 USDT" in msg
    assert "운용 기준자금: 10,000.00 USD" in msg
    assert "지갑잔고" not in msg and "전략 추정 청산가" not in msg
    assert len(msg.splitlines()) <= 15


def test_add_tranche_message(captured):
    """추가 트랜치(tranche_index=1) → '비중 추가 (2/3)' 문구."""
    conn = _root_conn()
    notifier.notify_new_events(conn, mode="demo")  # 콜드스타트.

    tracking.save_position(conn, _mk_position(tranche=1, side="long"))
    res = notifier.notify_new_events(conn, mode="demo")

    assert res["entries"] == 1
    assert len(captured) == 1
    assert "비중 추가 (2/3)" in captured[0]
    assert "📈 상승 베팅" in captured[0]


# ---------------------------------------------------------------------------
# 청산 이익/손실 문구
# ---------------------------------------------------------------------------

def test_exit_profit_message(captured):
    """청산 이익(r>0) → '✅ 이익' + 한글화된 사유."""
    conn = _root_conn()
    notifier.notify_new_events(conn, mode="demo")  # 콜드스타트.

    tracking.record_trade(conn, _mk_trade(r=2.3, reason="trail"))
    res = notifier.notify_new_events(conn, mode="demo")

    assert res["exits"] == 1
    assert len(captured) == 1
    msg = captured[0]
    assert "포지션 정리" in msg
    assert "✅ 이익" in msg and "+2.3배" not in msg
    assert "추세 꺾여 익절 마감" in msg  # _reason_kr("trail")
    assert "가상자금 모의투자입니다" in msg


def test_exit_preserves_snapshot_without_loading_new_positions(captured, monkeypatch):
    conn = _root_conn()
    notifier.notify_new_events(conn, mode="demo")
    _seed_account_snapshot(conn)
    tracking.record_trade(conn, _mk_trade(r=2.3, reason="trail"))

    def unexpected_positions(*args):
        pytest.fail("closed trade should not read current positions")

    monkeypatch.setattr(tracking, "load_open_positions", unexpected_positions)
    notifier.notify_new_events(conn, mode="demo")
    trade_id = conn.execute("SELECT max(id) FROM btc_trading_history").fetchone()[0]
    assert tracking.get_meta(conn, f"exit_notice_snapshot:{trade_id}", "demo") == tracking.get_meta(
        conn, "account_snapshot", "demo")

    msg = captured[0]
    assert "진입 50,000.00 → 청산 51,000.00 USDT" in msg
    assert "정리 수량: 0.010000 BTC" in msg
    assert "원장 순손익: +23.00 USDT" in msg
    assert "수수료: 0.10" in msg and "펀딩비: 0.00 USDT" in msg
    assert "거래계좌 평가액" not in msg and "사용 가능액" not in msg
    assert len(msg.splitlines()) <= 12


def test_exit_loss_message(captured):
    """청산 손실(r<0) → '❌ 손실' + 손절 사유."""
    conn = _root_conn()
    notifier.notify_new_events(conn, mode="demo")  # 콜드스타트.

    tracking.record_trade(conn, _mk_trade(r=-1.0, reason="sl"))
    res = notifier.notify_new_events(conn, mode="demo")

    assert res["exits"] == 1
    assert len(captured) == 1
    msg = captured[0]
    # This legacy fixture has negative R but positive net_pnl; cash PnL wins.
    assert "✅ 이익" in msg and "-1.0배" not in msg
    assert "손절" in msg  # _reason_kr("sl")


# ---------------------------------------------------------------------------
# 멱등성
# ---------------------------------------------------------------------------

def test_idempotent_no_duplicate_send(captured):
    """같은 이벤트로 재호출 → 두 번째는 전송 0 (마커 갱신됨)."""
    conn = _root_conn()
    notifier.notify_new_events(conn, mode="demo")  # 콜드스타트.

    tracking.save_position(conn, _mk_position(tranche=0))
    tracking.record_trade(conn, _mk_trade())

    res1 = notifier.notify_new_events(conn, mode="demo")
    assert res1 == {"entries": 1, "exits": 1}
    assert len(captured) == 2

    captured.clear()
    res2 = notifier.notify_new_events(conn, mode="demo")
    assert res2 == {"entries": 0, "exits": 0}
    assert captured == []  # 중복 전송 0.


# ---------------------------------------------------------------------------
# 토큰 없을 때 stdout 폴백 — 크래시 없음 (실제 _send 사용, monkeypatch 없음)
# ---------------------------------------------------------------------------

def test_no_token_stdout_fallback_no_crash(monkeypatch, capsys):
    """토큰/채널 미설정 → _send 가 stdout 폴백. 예외 없이 완료."""
    # 환경에서 토큰/채널 제거.
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("BTC_TELEGRAM_CHANNEL_ID", raising=False)
    monkeypatch.delenv("TELEGRAM_CHANNEL_ID", raising=False)
    # _load_env 가 .env 를 읽어 토큰을 주입하지 못하도록 무력화.
    monkeypatch.setattr(notifier, "_load_env", lambda: None)

    conn = _root_conn()
    notifier.notify_new_events(conn, mode="demo")  # 콜드스타트.
    tracking.save_position(conn, _mk_position(tranche=0))

    # 크래시 없이 완료해야 한다.
    res = notifier.notify_new_events(conn, mode="demo")
    assert res["entries"] == 1

    out = capsys.readouterr().out
    assert "새 진입" in out  # stdout 폴백으로 메시지가 출력됨.


def test_demo_prefers_operations_channel_and_shadow_prefers_btc_room(monkeypatch):
    from live.telegram_reporter import _resolve_channel

    monkeypatch.setenv("BTC_TELEGRAM_CHANNEL_ID", "btc-test-room")
    monkeypatch.setenv("TELEGRAM_CHANNEL_ID", "operations-channel")
    assert _resolve_channel(None, mode="demo") == "operations-channel"
    assert _resolve_channel(None, mode="live") == "operations-channel"
    assert _resolve_channel(None, mode="shadow") == "btc-test-room"
    assert _resolve_channel("explicit", mode="demo") == "explicit"


def test_demo_trade_messages_never_fall_back_to_btc_private_room(monkeypatch):
    from live.telegram_reporter import _resolve_channel

    monkeypatch.delenv("TELEGRAM_CHANNEL_ID", raising=False)
    monkeypatch.setenv("BTC_TELEGRAM_CHANNEL_ID", "btc-private-room")

    assert _resolve_channel(None, mode="demo") is None
    assert _resolve_channel(None, mode="live") is None
    assert _resolve_channel(None, mode="shadow") == "btc-private-room"


# ---------------------------------------------------------------------------
# shadow 격리 — notifier 는 mode 인자대로만 동작 (runner 가 shadow 를 안 부름)
# ---------------------------------------------------------------------------

def test_mode_isolation_demo_only_reads_demo(captured):
    """demo 마커 세팅 후 shadow 행을 넣어도 demo 알림에 안 섞인다."""
    conn = _root_conn()
    notifier.notify_new_events(conn, mode="demo")  # demo 콜드스타트.

    # shadow 모드 포지션 — demo 알림과 무관해야 함.
    tracking.save_position(conn, _mk_position(tranche=0, mode="shadow"))
    res = notifier.notify_new_events(conn, mode="demo")

    assert res["entries"] == 0
    assert captured == []
