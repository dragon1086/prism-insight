"""Season 3 public performance wording and numbers (from 2027-01-01).

Two bases, never mixed in one message:
- Simulator messages (batch Telegram): the strategy ledger. Per-trade statistics only
  (win rate, average win, average loss, win/loss ratio) for trades bought and closed this season.
  Positions carried over from Season 2 are counted apart: their return starts at the old buy price.
- Account report (18:00 Telegram): the primary account's daily valuation ledger
  (prism_core/account_nav.py) as a time-weighted return against the same-period index.

Summed per-trade returns and target prices are not shown (summed returns misstate a
portfolio return; a target price reads as a promised return).
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

from prism_core import account_nav as nav

SEASON3_START = "2027-01-01"
SEASON2_START_AMOUNT = {"kr": 9_969_801, "us": 10_000}  # KRW, USD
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


def season3_trade_stats(trades: Iterable[Tuple[Any, Any]]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """trades closed this season as (profit_rate, buy_date) -> (bought this season, carried over from Season 2)."""
    new, carried = [], []
    for rate, buy_date in trades:
        (new if str(buy_date or "")[:10] >= SEASON3_START else carried).append(rate)
    return closed_trade_stats(new), closed_trade_stats(carried)


def _pct(value: Optional[float]) -> str:
    return "없음" if value is None else f"{value:+.2f}%"


def _trade_stats_lines(stats: Dict[str, Any]) -> str:
    ratio = "없음" if stats["ratio"] is None else f"{stats['ratio']:.2f}"
    return (f"- {stats['count']}건 · 승률 {stats['win_rate']:.1f}% ({stats['wins']}승 {stats['losses']}패)\n"
            f"- 평균 수익 {_pct(stats['avg_win'])} · 평균 손실 {_pct(stats['avg_loss'])} · 손익비 {ratio}\n")


def trade_stats_block(stats: Dict[str, Any], carried: Dict[str, Any]) -> str:
    text = f"🔸 청산 매매 통계 (시즌3, {SEASON3_START} 이후 매수)\n"
    text += _trade_stats_lines(stats) if stats["count"] else "- 아직 청산한 매매가 없습니다.\n"
    if carried["count"]:
        text += ("🔸 시즌2에서 넘어온 종목의 청산 (위 통계에서 제외)\n" + _trade_stats_lines(carried)
                 + "- 시즌2 매수가부터 계산해 시즌2에 오르내린 몫이 들어 있습니다.\n")
    if stats["count"] or carried["count"]:
        text += "- 매매별 수익률 통계이며 계좌 수익률과 다릅니다.\n"
    return text + "\n"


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
    # A holiday snapshot can be the base row: name the last session it carries (12-31 -> 12-30 close).
    held = [d for closes in index_closes.values() for d in closes if d <= base["date"]]
    return {"base_date": max(held) if held else base["date"], "as_of": last["date"], "days": days if len(curve) > 1 else 0,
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


def season2_result(conn, market: str, start_amount: float, total_now: float, cash_now: float,
                   quantities: Dict[str, float]) -> Dict[str, Any]:
    """Season 2 profit without deposits/withdrawals, up to the live total assets.
    A cash change since the latest daily row counts as a flow only while holdings are unchanged.
    shortcut: with trades since that row a new flow stays in the profit until the next snapshot;
    Season 2 ends 2026-12-31 and Season 3 reads the daily rows only."""
    import json
    import sqlite3
    try:
        rows = nav.load_rows(conn, market)
    except sqlite3.OperationalError:
        rows = []
    live_flow = 0.0
    if rows:
        last = rows[-1]
        held = {code: h["quantity"] for code, h in json.loads(last["holdings_json"]).items()}
        if held == quantities:
            live_flow = nav.classify_flow(cash_now - last["cash"], last["total_assets"])
    # the start amount leads the chain, the live total closes it
    chain = [{"date": "", "total_assets": start_amount}, *rows,
             {"date": "", "total_assets": total_now, "external_flow": live_flow}]
    curve = nav.twr_curve(chain)
    if len(curve) < len(chain):  # a day with an unknown flow
        return {"known": False}
    flow = sum(p["external_flow"] for p in curve)
    return {"known": True, "net_flow": flow, "profit": total_now - start_amount - flow,
            "return_pct": curve[-1]["twr_pct"]}


def season2_dashboard_fields(conn, market: str, portfolio: List[Dict[str, Any]],
                             account: Dict[str, Any]) -> Dict[str, Any]:
    """Season 2 return of the real account for the web dashboard card, without deposits/withdrawals.
    Empty without an account snapshot; season_return_pct is None when a flow is unknown."""
    cash = (account.get("total_cash") if market == "kr" else
            (account.get("usd_cash") or 0) + (account.get("net_unsettled_usd") or 0)) or 0
    total = account.get("total_eval_amount") or 0
    if market == "us":
        total = account.get("total_asset_usd") or total + cash
    if not total:
        return {}
    result = season2_result(conn, market, SEASON2_START_AMOUNT[market], total, cash,
                            {s["ticker"]: float(s.get("quantity") or 0) for s in portfolio})
    return {"season_return_pct": result.get("return_pct"), "season_net_flow": result.get("net_flow")}


def season_rows(conn, market: str) -> List[Dict[str, Any]]:
    """The base row (last valuation before the season) plus every row of the season."""
    import sqlite3
    try:
        rows = nav.load_rows(conn, market)
    except sqlite3.OperationalError:
        return []
    before = [r for r in rows if r["date"] < SEASON3_START]
    return before[-1:] + [r for r in rows if r["date"] >= SEASON3_START]


# --- Web dashboard (examples/generate_*dashboard_json.py) ---

RISK_MIN_SESSIONS = 60  # volatility/beta on fewer sessions mislead, so they wait
TARGET_KEYS = ("target_price", "new_target_price", "expected_return_pct", "target_provenance")


# "목표가 130,000원", "목표 기준 267,000원", "목표 수익률 +20%", "247.40달러 목표" in AI-written text
# ("목표 비중 55%" is an allocation and stays)
TARGET_TEXT = re.compile(r"목표\s*(?:가격|주가|가|수익률|수익)?\s*(?:기준)?\s*(?:은|는|인|:|=)?\s*"
                         r"[+\-]?\$?\s*\d[\d,.]*(?:\s*(?:원|달러|%))?"
                         r"|\$?\d[\d,.]*\s*(?:원|달러)?\s*목표(?:가격|주가|가)?")
TARGET_MASK = "목표가(표시 안 함)"


def _mask_text(value: Any) -> Any:
    if isinstance(value, str):
        return TARGET_TEXT.sub(TARGET_MASK, value)
    if isinstance(value, list):
        return [_mask_text(v) for v in value]
    if isinstance(value, dict):
        return {k: _mask_text(v) for k, v in value.items()}
    return value


def hide_target_prices(items: Iterable[Dict[str, Any]]) -> None:
    """Drop target prices and expected returns (row and scenario) from public dashboard rows,
    and mask target figures inside AI-written text."""
    for item in items:
        for holder in (item, item.get("scenario")):
            if isinstance(holder, dict):
                for key in TARGET_KEYS:
                    holder.pop(key, None)
        item.update(_mask_text(item))


def _monthly_returns(curve: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    ends: Dict[str, float] = {}
    for point in curve[1:]:
        ends[point["date"][:7]] = 1 + point["twr_pct"] / 100
    out, prev = [], 1.0
    for month, growth in ends.items():
        out.append({"month": month, "return_pct": (growth / prev - 1) * 100})
        prev = growth
    return out


def _risk(curve: List[Dict[str, Any]], benchmark: Dict[str, float]) -> Optional[Dict[str, Any]]:
    """Annualized volatility and beta on index sessions only (holiday rows would add zero days)."""
    points = [p for p in curve if p["date"] in benchmark]
    acct, mkt = [], []
    for prev, cur in zip(points, points[1:]):
        acct.append((1 + cur["twr_pct"] / 100) / (1 + prev["twr_pct"] / 100) - 1)
        mkt.append(benchmark[cur["date"]] / benchmark[prev["date"]] - 1)
    if len(acct) < 2:
        return None
    ma, mm = sum(acct) / len(acct), sum(mkt) / len(mkt)
    var_a = sum((a - ma) ** 2 for a in acct) / (len(acct) - 1)
    var_m = sum((m - mm) ** 2 for m in mkt) / (len(mkt) - 1)
    cov = sum((a - ma) * (m - mm) for a, m in zip(acct, mkt)) / (len(acct) - 1)
    return {"sessions": len(acct), "volatility_pct": (var_a ** 0.5) * (252 ** 0.5) * 100,
            "benchmark_volatility_pct": (var_m ** 0.5) * (252 ** 0.5) * 100,
            "beta": cov / var_m if var_m else None}


def dashboard_block(conn, market: str, index_closes: Dict[str, Dict[str, float]],
                    trades: List[Dict[str, Any]], previous_start: str,
                    now: Optional[dt.datetime] = None) -> Optional[Dict[str, Any]]:
    """Season 3 numbers for the web dashboard; None before the season starts.
    index_closes: {display name: {YYYY-MM-DD: close}}, the first one is the main benchmark.
    trades: simulator closed trades (buy_date, sell_date, profit_rate)."""
    if not season3_active(now):
        return None
    rows = season_rows(conn, market)
    perf = account_performance(rows, index_closes)
    curve = nav.twr_curve(rows)
    names = list(index_closes)
    points = []
    if perf:
        bases = [_close_on_or_before(index_closes[n], perf["base_date"]) for n in names]
        for p in curve:
            point = {"date": p["date"], "account": p["twr_pct"]}
            for i, (name, base) in enumerate(zip(names, bases), 1):
                close = _close_on_or_before(index_closes[name], p["date"])
                point[f"idx{i}"] = (close / base - 1) * 100 if close and base else None
            points.append(point)
    risk = None
    if perf and names and perf["days"] >= RISK_MIN_SESSIONS:
        risk = _risk(curve, index_closes[names[0]])

    def day(trade):
        return str(trade.get("sell_date") or "")[:10]

    stats, carried = season3_trade_stats(
        (t.get("profit_rate"), t.get("buy_date")) for t in trades if day(t) >= SEASON3_START)
    previous = [t for t in trades if previous_start <= day(t) < SEASON3_START]
    return {"start": SEASON3_START, "index_names": names, "account": perf, "curve": points,
            "monthly": _monthly_returns(curve), "risk": risk, "risk_min_sessions": RISK_MIN_SESSIONS,
            "simulator_stats": stats, "carried_stats": carried,
            "previous": {**closed_trade_stats(t.get("profit_rate") for t in previous),
                         "from": min((day(t) for t in previous), default=None),
                         "to": max((day(t) for t in previous), default=None)}}
