"""Season 3 public performance wording and numbers (from 2027-01-01).

Two bases, never mixed in one message:
- Simulator messages (batch Telegram): the strategy ledger. Per-trade statistics only
  (win rate, average win, average loss, win/loss ratio) for trades closed this season.
- Account report (18:00 Telegram): the primary account's daily valuation ledger
  (prism_core/account_nav.py) as a time-weighted return against the same-period index.

Summed per-trade returns and target prices are not shown (summed returns misstate a
portfolio return; a target price reads as a promised return).
"""
from __future__ import annotations

import datetime as dt
from typing import Any, Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

from prism_core import account_nav as nav

SEASON3_START = "2027-01-01"
KST = ZoneInfo("Asia/Seoul")

SIMULATOR_DISCLAIMER = (
    "유의사항\n"
    "- 프리즘 시뮬레이터는 정해진 칸 단위로 자금을 나눈 가상 운용 기록이며, 실계좌와 금액·체결이 다를 수 있습니다.\n"
    "- 과거 수익률은 미래 수익을 보장하지 않으며, 원금 손실이 발생할 수 있습니다.\n"
    "- 특정 종목의 매수·매도 권유가 아니며, 운영자는 금융투자업자가 아니고 개별 투자 상담을 제공하지 않습니다."
)
ACCOUNT_DISCLAIMER = (
    "유의사항\n"
    "- 대표 계좌의 운용 기록을 공개하는 것이며, 특정 종목의 매수·매도 권유가 아닙니다.\n"
    "- 과거 수익률은 미래 수익을 보장하지 않으며, 원금 손실이 발생할 수 있습니다.\n"
    "- 운영자는 금융투자업자가 아니며, 개별 투자 상담을 제공하지 않습니다."
)
ACCOUNT_BASIS = "수익률 기준: 매일 장 마감 평가액의 시간가중수익률(입출금 제외, 수수료·세금 차감, 평가손익 포함)"


def season3_active(now: Optional[dt.datetime] = None) -> bool:
    now = now or dt.datetime.now(KST)
    return now.astimezone(KST).date().isoformat() >= SEASON3_START


def closed_trade_stats(profit_rates: Iterable[float]) -> Dict[str, Any]:
    rates = [float(r) for r in profit_rates if r is not None]
    wins = [r for r in rates if r > 0]
    losses = [r for r in rates if r <= 0]
    avg_win = sum(wins) / len(wins) if wins else None
    avg_loss = sum(losses) / len(losses) if losses else None
    ratio = avg_win / abs(avg_loss) if avg_win is not None and avg_loss else None
    return {"count": len(rates), "wins": len(wins), "losses": len(losses),
            "win_rate": len(wins) / len(rates) * 100 if rates else None,
            "avg_win": avg_win, "avg_loss": avg_loss, "ratio": ratio}


def _pct(value: Optional[float]) -> str:
    return "없음" if value is None else f"{value:+.2f}%"


def trade_stats_block(stats: Dict[str, Any]) -> str:
    head = f"🔸 청산 매매 통계 (시즌3, {SEASON3_START} 이후)\n"
    if not stats["count"]:
        return head + "- 아직 청산한 매매가 없습니다.\n\n"
    ratio = "없음" if stats["ratio"] is None else f"{stats['ratio']:.2f}"
    return (head
            + f"- {stats['count']}건 · 승률 {stats['win_rate']:.1f}% ({stats['wins']}승 {stats['losses']}패)\n"
            + f"- 평균 수익 {_pct(stats['avg_win'])} · 평균 손실 {_pct(stats['avg_loss'])} · 손익비 {ratio}\n"
            + "- 매매별 수익률 통계이며 계좌 수익률과 다릅니다.\n\n")


def account_performance(rows: List[Dict[str, Any]], index_closes: Dict[str, Dict[str, float]]) -> Optional[Dict[str, Any]]:
    """rows: account_nav_daily rows from the base (last close before the season) onward.
    index_closes: {index name: {YYYY-MM-DD: close}}. None when there is no base row."""
    curve = nav.twr_curve(rows)
    if not curve:
        return None
    base, last = curve[0], curve[-1]
    flows = sum(p["external_flow"] for p in curve[1:])
    indexes = {}
    for name, closes in index_closes.items():
        start, end = _close_on_or_before(closes, base["date"]), _close_on_or_before(closes, last["date"])
        indexes[name] = (end / start - 1) * 100 if start and end else None
    # Snapshots also run on exchange holidays (unchanged values), so count sessions from the index.
    sessions = [d for closes in index_closes.values() for d in closes if base["date"] < d <= last["date"]]
    days = len(set(sessions)) if sessions else len(curve) - 1
    return {"base_date": base["date"], "as_of": last["date"], "days": days if len(curve) > 1 else 0,
            "twr_pct": last["twr_pct"], "mdd_pct": nav.max_drawdown_pct(curve), "base_value": base["total_assets"],
            "net_flow": flows, "invested": base["total_assets"] + flows, "value": last["total_assets"],
            "indexes": indexes, "stopped_early": len(curve) < len(rows)}


def _close_on_or_before(closes: Dict[str, float], date: str) -> Optional[float]:
    keys = [d for d in closes if d <= date]
    return closes[max(keys)] if keys else None


def account_performance_block(perf: Optional[Dict[str, Any]], money) -> str:
    if perf is None:
        return "- 시즌3 수익률: 평가액 기록을 읽지 못해 이번에는 표시하지 않습니다.\n"
    if perf["days"] == 0:
        return (f"- 시즌3 수익률: 첫 거래일 마감 뒤부터 표시합니다 "
                f"(기준 {perf['base_date']} 평가액 {money(perf['base_value'])}).\n")
    idx = " · ".join(f"{name} {_pct(v)}" for name, v in perf["indexes"].items())
    lines = (f"- 산출 기간: {perf['base_date']} 종가 ~ {perf['as_of']} 종가 ({perf['days']}거래일)\n"
             f"- 계좌 누적 수익률: {_pct(perf['twr_pct'])}\n"
             f"- 같은 기간 지수: {idx} (가격지수)\n"
             f"- 최대 낙폭: {_pct(perf['mdd_pct'])}\n"
             f"- 투입 원금 {money(perf['invested'])} (시작 평가액 {money(perf['base_value'])}, "
             f"입출금 {'+' if perf['net_flow'] >= 0 else '-'}{money(abs(perf['net_flow']))}) · "
             f"평가액 {money(perf['value'])}\n")
    if perf["stopped_early"]:
        lines += "- 입출금 확인이 필요한 날이 있어 그 전날까지만 계산했습니다.\n"
    return lines


def season_rows(conn, market: str) -> List[Dict[str, Any]]:
    """The base row (last valuation before the season) plus every row of the season."""
    import sqlite3
    try:
        rows = nav.load_rows(conn, market)
    except sqlite3.OperationalError:
        return []
    before = [r for r in rows if r["date"] < SEASON3_START]
    return before[-1:] + [r for r in rows if r["date"] >= SEASON3_START]
