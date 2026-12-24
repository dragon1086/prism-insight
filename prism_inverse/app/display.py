"""How the live lane is shown (presentation only): channel messages, the portfolio-summary block, the dashboard block.

The lane keeps its own ledger (``runtime/inverse_lane.sqlite``); nothing here reads or writes a database.
Inverse rows are always labelled as inverse and listed apart from the stock rows, with one combined line beside
them (user decision 2026-12-24: shown separately and also combined). Only the first account's rows are shown.
"""

from __future__ import annotations

from datetime import date
from typing import Mapping, Optional, Sequence

from prism_inverse.domain.lane import CLOSED, OPEN, ORDERED_BUY, ORDERED_SELL
from prism_inverse.domain.virtual import KR_RULES, NOPROG_DAY, US_RULES

KR_NAMES = {"251340": "KODEX 코스닥150선물인버스", "114800": "KODEX 인버스", "252670": "KODEX 200선물인버스2X"}
SIGNALS = {"KQ_X10": "코스닥 10일선 이탈", "KQ_FR": "코스닥 급락 뒤 반등 실패", "K200_SEMI": "반도체 급락 뒤 코스피200 재이탈"}
REASONS = {"STOP": "손절선", "TARGET": "목표선", "TIME": "보유 기한", "NOPROG": f"{NOPROG_DAY}일째에도 이익이 아님",
           "TRAIL": "추적 손절선", "LIVE_TIMEOUT": "시한 정리"}
STATUS = {ORDERED_BUY: "매수 예약(체결 확인 전)", OPEN: "보유 중", ORDERED_SELL: "매도 예약"}
NOT_FILLED = {"NO_FILL": "증권사에서 체결되지 않았습니다", "NO_FREE_SLOT": "계좌에 빈 칸이 없습니다",
              "SLOT_USAGE_UNKNOWN": "계좌 사용 칸을 확인하지 못했습니다", "MISSING_REF_PRICE": "기준 가격이 없습니다",
              "BUY_FAILED": "증권사가 주문을 받지 않았습니다"}
CHANNEL_KINDS = ("buy_ok", "fill", "sell_ok", "exit", "reject", "buy_failed")   # the rest are maintenance-chat only


def _us_sector(family: str) -> str:
    return family.removeprefix("US_2BR_")


def product_label(market: str, family: str, code: str) -> str:
    if market == "KR":
        return f"{KR_NAMES.get(code, code)}({code})"
    return f"{code}({_us_sector(family)} 업종 인버스)"


def signal_label(market: str, family: str) -> str:
    return SIGNALS.get(family, family) if market == "KR" else f"{_us_sector(family)} 업종 급락 뒤 재이탈"


def _price(market: str, value: Optional[float]) -> str:
    if value is None:
        return "확인 안 됨"
    return f"{value:,.0f}원" if market == "KR" else f"${value:,.2f}"


def _pct(ret: Optional[float]) -> str:
    return "확인 안 됨" if ret is None else f"{ret * 100:+.2f}%"


def _days(start: Optional[date], end: date) -> str:
    return f"{(end - start).days}일" if start else "확인 안 됨"


def rules_line(market: str) -> str:
    r = KR_RULES if market == "KR" else US_RULES
    return (f"손절 {r.stop_atr:g}배·목표 {r.target_atr:g}배(평균 변동폭 기준) · {NOPROG_DAY}일째에도 이익이 아니면 정리 · "
            f"최대 {r.max_held}거래일")


def trade_messages(market: str, day: date, changes: Sequence[tuple], primary: Optional[str]) -> list[str]:
    """Channel messages for what the live lane did to the first account in this run, in order."""
    out = []
    for kind, p in changes:
        if p.account != primary or kind not in CHANNEL_KINDS:
            continue
        label = product_label(market, p.family, p.product)
        if kind == "buy_ok":
            size = f" · 비중 {p.slots:g}칸" if p.slots else ""
            out.append(f"🔻 인버스 매수 예약: {label}\n신호: {signal_label(market, p.family)}\n"
                       f"주문: 다음 거래일 시가 매수{size}\n청산 규칙: {rules_line(market)}")
        elif kind == "fill":
            out.append(f"✅ 인버스 매수 체결: {label}\n체결가: {_price(market, p.entry_price)}")
        elif kind == "sell_ok":
            out.append(f"🔺 인버스 매도 예약: {label}\n사유: {REASONS.get(p.exit_reason, p.exit_reason or '확인 안 됨')}\n"
                       f"주문: 다음 거래일 시가 매도\n매수가: {_price(market, p.entry_price)} · 보유 {_days(p.filled, day)}")
        elif kind == "exit":
            out.append(f"💰 인버스 매도 체결: {label}\n"
                       f"매수가 {_price(market, p.entry_price)} → 매도가 {_price(market, p.exit_price)}(시가 기준)\n"
                       f"수익률: {_pct(p.ret)} · 보유 {_days(p.filled, day)} · "
                       f"사유: {REASONS.get(p.exit_reason, p.exit_reason or '확인 안 됨')}")
        else:
            why = NOT_FILLED.get((p.error or "").split(":")[0], "사유를 확인하지 못했습니다")
            out.append(f"⚠️ 인버스 매수 미체결: {label}\n사유: {why}")
    return out


def _stats(rets: Sequence[float]) -> dict:
    wins, losses = [r for r in rets if r > 0], [r for r in rets if r <= 0]
    avg_win = sum(wins) / len(wins) if wins else None
    avg_loss = sum(losses) / len(losses) if losses else None
    return {"trades": len(rets), "wins": len(wins), "win_rate": len(wins) / len(rets) if rets else None,
            "avg_win": avg_win, "avg_loss": avg_loss,
            "payoff": avg_win / abs(avg_loss) if avg_win is not None and avg_loss else None}


def lane_view(market: str, rows: Sequence[Mapping], today: Optional[date] = None) -> dict:
    """Open and closed live positions of the first account, as plain values (JSON-ready).
    ``rows``: the market's ledger rows oldest first (adapters.sqlite_store.live_rows); none = empty view."""
    today = today or date.today()
    seen, open_rows, closed = set(), [], []
    for r in rows:
        if r["trade_id"] in seen or r["status"] not in (*STATUS, CLOSED):
            continue
        seen.add(r["trade_id"])
        filled = date.fromisoformat(r["filled"]) if r.get("filled") else None
        row = {"code": r["product"], "label": product_label(market, r["family"], r["product"]),
               "signal": signal_label(market, r["family"]), "opened": r.get("opened"), "filled": r.get("filled"),
               "entry_price": r.get("entry_price"), "slots": r.get("slots")}
        if r["status"] == CLOSED:
            end = date.fromisoformat(r["closed"]) if r.get("closed") else None
            closed.append({**row, "closed": r.get("closed"), "exit_price": r.get("exit_price"), "ret": r.get("ret"),
                           "days": (end - filled).days if end and filled else None,
                           "reason": REASONS.get(r.get("exit_reason"), r.get("exit_reason"))})
        else:
            open_rows.append({**row, "status": r["status"], "status_label": STATUS[r["status"]], "current_price": None,
                              "ret": None, "days": (today - filled).days if filled else None})
    known = [c["ret"] for c in closed if c["ret"] is not None]
    return {"market": market, "open": open_rows, "closed": closed,
            "stats": {**_stats(known), "unknown": len(closed) - len(known)}}


def mark(view: dict, prices: Mapping[str, Optional[float]]) -> dict:
    """Fill current price and return of the open rows from ``prices`` (code -> price); a missing price stays unknown."""
    for o in view["open"]:
        px = prices.get(o["code"])
        if px and o["entry_price"]:
            o["current_price"], o["ret"] = px, px / o["entry_price"] - 1
    return view


def portfolio_block(view: dict, stock_count: int, stock_trades: Optional[int] = None,
                    stock_wins: Optional[int] = None) -> str:
    """The inverse section of the portfolio summary plus the combined lines; empty while the lane has no history."""
    market, opened, st = view["market"], view["open"], view["stats"]
    if not opened and not view["closed"]:
        return ""
    lines = ["🔻 인버스 (별도 장부):"]
    for o in opened:
        size = f" · {o['slots']:g}칸" if o["slots"] else ""
        lines.append(f"- {o['label']} · {o['status_label']}{size}")
        if o["status"] != ORDERED_BUY:
            lines.append(f"  매수가: {_price(market, o['entry_price'])} / 현재가: {_price(market, o['current_price'])}")
            lines.append(f"  수익률: {_pct(o['ret'])} / 보유기간: {o['days'] if o['days'] is not None else '확인 안 됨'}일")
    if not opened:
        lines.append("- 보유 없음")
    if st["trades"]:
        lines.append(f"- 청산 {st['trades']}건 · 승률 {st['win_rate'] * 100:.0f}% · 평균 수익 {_pct(st['avg_win'])} / "
                     f"평균 손실 {_pct(st['avg_loss'])}"
                     + (f" / 손익비 {st['payoff']:.2f}" if st["payoff"] is not None else ""))
    if st["unknown"]:
        lines.append(f"- 수익률 확인 안 된 청산 {st['unknown']}건")
    lines += ["", "🔸 주식 + 인버스 합산:",
              f"- 보유: 주식 {stock_count}종목 + 인버스 {len(opened)}종목 = {stock_count + len(opened)}종목"]
    if stock_trades is not None and stock_wins is not None and st["trades"]:
        total = stock_trades + st["trades"]
        lines.append(f"- 청산 매매: 주식 {stock_trades}건 + 인버스 {st['trades']}건 = {total}건 · "
                     f"승률 {(stock_wins + st['wins']) / total * 100:.2f}%")
    return "\n".join(lines) + "\n\n"
