"""Dr. K market-direction model (Morales & Kacher, ch.7) as a SHADOW baseline — pure, no I/O.

Research comparison baseline only: nothing in the gate, batch, prompt or order paths imports this
module (``tests/test_drk_market_direction.py`` pins that). Production direction stays
``cores/market_pulse.py``.

Book rules (owner notes ``drk-market-direction-model.md``: 1st read pp.310-321, 2nd read of the
chart examples pp.322-333) mapped to code. Distribution days, sell signals and buy invalidations use
the primary index (NASDAQ in the book); the optional second index (S&P 500) only joins the FTD.

* State ``INVESTED`` (after a buy signal) / ``CASH`` (after a sell signal). Starts ``INVESTED``.
* Distribution day, volume up vs the prior session required:
  (a) close <= -0.1% (2008-05-16: -0.19% counts even with a close in the upper half), except a
      new 20-session low that closes in the upper half of its range (support, 1998-10-08);
  (b) -0.1% < close < +0.1% and the close in the bottom 25% of the range (long upper wick:
      2008-05-14, 2009-08-28); a close in the upper half is not distribution (2006-03-08);
  (c) churning: -0.1% < close < +0.1% (the book: "under 0.1%"), the close in the lower half (a long
      lower wick excludes it, 2009-05-06), volume up "sharply" and a "wide" range. ASSUMPTION for
      the two unnamed numbers: volume >= +20% and the range >= the 20-session average range;
  (d) hold on index-event days — ASSUMPTION for the confirmation rule: a candidate on an
      event day (quad witching, Russell, MSCI; KR K200 change, quarterly expiry, MSCI) counts
      only if the next close is lower than the event-day close.
  Expiry: the 20-session window only (no +5% recovery expiry).
* Sell: the day a distribution day brings the 20-session count to >= 5 is the ready day; a later
  low under the ready-day low is the sell signal. A later high over the ready-day high voids it.
  When both happen on the same bar (intrabar order unknown) the close decides: close under the
  ready low = sell, otherwise void. The break is also void when that bar closes in the upper half
  of its range on the highest volume of the last ``climax_volume_window`` sessions (2008-10-10;
  ASSUMPTION: 250 sessions stands for the book's "record" volume). A ready day survives a buy
  invalidation, so its break is still recorded as the sell signal (2008-01-02 ready, 01-03 sell).
* Rally attempt (CASH), per index: day 1 = first close above the prior close after a new low, or
  the new-low day itself when its close is in the upper half of its range. A low under the rally
  low restarts the count, except in a shallow correction (that low within ``shallow_pct`` = 6% of
  the highest high since the last buy signal that was not invalidated), where the count goes on
  (2009-10-06).
* Follow-through (buy): rally day >= ``ftd_min_day`` (4) on either index, and a gain >= that
  index's threshold on volume up on either index (2009-03-12: S&P day 5 while NASDAQ was day 3;
  2009-09-16: S&P +1.53%, NASDAQ +1.45%). Each index fixes its threshold on its rally day 1.
  The book's "day 4~7" cap is the ``ftd_max_day`` option, off by default: with it, a rally whose
  low is never undercut can never start again (NASDAQ replay stays in CASH from 1985 to 2026), and
  the book itself takes a late FTD in a shallow correction. Day-3 exceptions are not implemented
  (09-29 P2 rejected them).
* Buy-signal invalidation (back to CASH, rally inactive, low anchor kept): the next session's low
  under the signal-day low; for a signal on a gap-up day (open over the prior high), a later close
  under the close before the gap (2007-12-21 gap, 2008-01-02 invalid; ASSUMPTION: close, not the
  intraday low); or, after >= 5 new intraday highs since the signal, a down close under the
  signal-day close.
* After a buy signal the count is NOT reset. The first distribution day after the signal still
  counts but cannot be the ready day, unless it closes under the signal-day low (2nd read:
  1930-01-16 "first, so not a ready day", 1929-10-15 "first but under the signal low, so ready";
  2008-01-02 is the 5th day only with the post-signal days of 12-11 and 12-27 counted).

Missing high/low (or high == low): candle rules cannot be applied, so only rule (a) without the
candle filters runs and the record says ``candle_unknown``. Missing volume: no distribution day, no
FTD. Missing ``open`` (optional attribute): no gap-up rule.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import date as _date
from typing import Callable, Dict, FrozenSet, Iterable, List, Optional, Sequence

INVESTED = "INVESTED"
CASH = "CASH"

SIGMA_LOOKBACK = 60


def _sd(returns: Sequence[float]) -> Optional[float]:
    return statistics.stdev(returns) if len(returns) >= SIGMA_LOOKBACK else None


def _mad_sd(returns: Sequence[float]) -> Optional[float]:
    if len(returns) < SIGMA_LOOKBACK:
        return None
    med = statistics.median(returns)
    return 1.4826 * statistics.median(abs(r - med) for r in returns)


def _linear(sigma: Optional[float]) -> Optional[float]:
    # Line through the book's six era thresholds vs NASDAQ daily sigma (1974-2010); not fitted to trades.
    return None if sigma is None else 0.85 + 0.43 * sigma


# FTD threshold (%) from the last 60 daily % returns up to rally day 1. Fixed at five; do not add more.
FTD_THRESHOLDS: Dict[str, Callable[[Sequence[float]], Optional[float]]] = {
    "fixed_1.25": lambda r: 1.25,
    "fixed_1.5": lambda r: 1.5,
    "lin_sd60": lambda r: _linear(_sd(r)),
    "lin_mad60": lambda r: _linear(_mad_sd(r)),
    "prop_sd60": lambda r: None if _sd(r) is None else 1.1 * _sd(r),
}


@dataclass(frozen=True)
class DrkConfig:
    ftd_threshold: str = "fixed_1.5"
    ftd_min_day: int = 4
    ftd_max_day: Optional[int] = None     # option: book's typical day-7 cap (locks out, see docstring)
    low_day_is_day1: bool = False        # option: count the new-low day as rally day 1
    dd_drop_pct: float = 0.1
    dd_window: int = 20
    sell_ready_count: int = 5
    churn: bool = True                   # ASSUMPTION thresholds below (book gives none)
    churn_min_volume_jump_pct: float = 20.0
    churn_range_window: int = 20         # range >= this many sessions' average range
    shallow_pct: float = 6.0
    climax_volume_window: int = 250      # ASSUMPTION: "record" volume
    event_dates: FrozenSet[str] = field(default_factory=frozenset)
    start_state: str = INVESTED


def event_dates(dates: Iterable[str], market: str) -> FrozenSet[str]:
    """Index-event sessions (approximate calendar rules; a holiday moves to the prior session).

    KR: 2nd Thursday of Mar/Jun/Sep/Dec (quarterly expiry; Jun/Dec also KOSPI200 change) and the
    last session of Feb/May/Aug/Nov (MSCI). US: 3rd Friday of Mar/Jun/Sep/Dec (quad witching +
    S&P rebalance), last Friday of June (Russell), last session of Feb/May/Aug/Nov (MSCI).
    Monthly option expiry is excluded: it showed no distribution clustering (2012-2026 check).
    """
    days = sorted({_date.fromisoformat(d) for d in dates})
    by_month: Dict[tuple, List[_date]] = {}
    for d in days:
        by_month.setdefault((d.year, d.month), []).append(d)
    weekday, nth = (3, 2) if market.lower() == "kr" else (4, 3)
    out = set()
    for (y, m), sessions in by_month.items():
        cal = [_date(y, m, k) for k in range(1, 32) if _valid(y, m, k)]
        targets = []
        if m in (2, 5, 8, 11):
            targets.append([d for d in cal if d.weekday() < 5][-1])
        if m in (3, 6, 9, 12):
            targets.append([d for d in cal if d.weekday() == weekday][nth - 1])
        if market.lower() != "kr" and m == 6:
            targets.append([d for d in cal if d.weekday() == 4][-1])
        for target in targets:
            prior = [d for d in sessions if d <= target]
            if prior and target <= days[-1]:   # an unfinished month has no event yet
                out.add(prior[-1])
    return frozenset(d.isoformat() for d in out)


def _valid(y: int, m: int, k: int) -> bool:
    try:
        _date(y, m, k)
        return True
    except ValueError:
        return False


class _Rally:
    """Per-index rally-attempt state (primary index, optional second index)."""

    def __init__(self) -> None:
        self.prev = None
        self.returns: List[float] = []
        self.peak: Optional[float] = None    # highest high since the last buy signal that held (or start)
        self.peak_before_signal: Optional[float] = None
        self.anchor_low: Optional[float] = None
        self.anchor_idx = 0
        self.day = 0
        self.low: Optional[float] = None
        self.threshold: Optional[float] = None
        self.n = -1

    def push(self, bar) -> None:
        prev, self.prev = self.prev, bar
        self.n += 1
        if prev is not None and prev.close > 0:
            self.returns = (self.returns + [(bar.close - prev.close) / prev.close * 100.0])[-SIGMA_LOOKBACK:]
        high = bar.high if bar.high is not None else bar.close
        self.peak = high if self.peak is None else max(self.peak, high)

    def reset(self, anchor: Optional[float]) -> None:
        self.anchor_low, self.anchor_idx = anchor, self.n
        self.day, self.low = 0, None


class DrkDirection:
    """Feed bars (date, close, volume, high, low, optional open) in order; ``second`` is the same
    session of the optional second index, or None."""

    def __init__(self, config: DrkConfig = DrkConfig()) -> None:
        if config.ftd_threshold not in FTD_THRESHOLDS:
            raise ValueError(f"unknown ftd_threshold {config.ftd_threshold!r}")
        self.cfg = config
        self.state = config.start_state
        self._bars: list = []
        self._dd_idx: List[int] = []          # counted distribution-day indices
        self._pending_hold: Optional[int] = None
        self._ready: Optional[dict] = None
        self._signal: Optional[dict] = None   # last buy signal (index, low, close, new_highs, max_high, gap_ref)
        self._first_dd_pending = False
        self._rallies = (_Rally(), _Rally())

    # ------------------------------------------------------------------ helpers
    def dd_count(self) -> int:
        i = len(self._bars) - 1
        return sum(1 for k in self._dd_idx if k > i - self.cfg.dd_window)

    def _classify(self, bar, prev, history: Sequence = ()) -> tuple:
        """Return (kind or None, candle_unknown); ``history`` = bars before ``bar``, oldest first."""
        if bar.volume is None or prev.volume is None or not bar.volume > prev.volume or prev.close <= 0:
            return None, False
        pct = (bar.close - prev.close) / prev.close * 100.0
        if bar.high is None or bar.low is None or not bar.high > bar.low:
            # No range (missing, or a flat close-only bar as in pre-1985 NASDAQ data).
            return ("down" if pct <= -self.cfg.dd_drop_pct else None), True
        pos = (bar.close - bar.low) / (bar.high - bar.low)
        if pct <= -self.cfg.dd_drop_pct:
            lows = [b.low for b in history[-self.cfg.dd_window:] if b.low is not None]
            if pos >= 0.5 and lows and bar.low < min(lows):
                return None, False          # new low closing in the upper half: support
            return "down", False
        if pct >= 0.1:
            return None, False
        if pos <= 0.25:
            return "upper_wick", False
        ranges = [b.high - b.low for b in history[-self.cfg.churn_range_window:]
                  if b.high is not None and b.low is not None]
        jump = (bar.volume / prev.volume - 1.0) * 100.0
        if (self.cfg.churn and pos < 0.5 and jump >= self.cfg.churn_min_volume_jump_pct
                and ranges and bar.high - bar.low >= sum(ranges) / len(ranges)):
            return "churn", False
        return None, False

    def _count_dd(self, idx: int, events: List[str]) -> None:
        bar = self._bars[idx]
        self._dd_idx.append(idx)
        events.append("dd_counted")
        if self._first_dd_pending and self._signal is not None:
            self._first_dd_pending = False
            if bar.close >= (self._signal["low"] if self._signal["low"] is not None else self._signal["close"]):
                events.append("dd_first_after_buy_not_ready")
                return
        if (self.state == INVESTED and self._ready is None
                and self.dd_count() >= self.cfg.sell_ready_count):
            self._ready = {"idx": idx, "high": bar.high, "low": bar.low}
            events.append("sell_ready")

    # ------------------------------------------------------------------ main
    def feed(self, bar, second=None) -> dict:
        prev = self._bars[-1] if self._bars else None
        was_cash = self.state == CASH
        history = self._bars[-max(self.cfg.dd_window, self.cfg.churn_range_window, self.cfg.climax_volume_window):]
        self._bars.append(bar)
        n = len(self._bars) - 1
        events: List[str] = []
        kind, candle_unknown = (None, False)
        primary, other = self._rallies
        pairs = [(primary, bar)] + ([(other, second)] if second is not None else [])
        prevs = {id(r): r.prev for r, _ in pairs}
        for r, b in pairs:
            r.push(b)

        # (d) resolve yesterday's held event-day candidate first.
        if self._pending_hold is not None:
            held = self._pending_hold
            self._pending_hold = None
            if bar.close < self._bars[held].close:
                events.append("dd_hold_confirmed")
                self._count_dd(held, events)
            else:
                events.append("dd_hold_dropped")

        if prev is not None:
            kind, candle_unknown = self._classify(bar, prev, history)
            if kind is not None:
                if bar.date in self.cfg.event_dates:
                    self._pending_hold = n
                    events.append(f"dd_held:{kind}")
                else:
                    events.append(f"dd:{kind}")
                    self._count_dd(n, events)

        if self.state == INVESTED:
            self._invested_step(bar, prev, n, events)
        self._ready_step(bar, history, n, events)
        if was_cash and self.state == CASH and not any(e.startswith("sell_signal") for e in events):
            self._cash_step(pairs, prevs, n, events)

        return {
            "date": bar.date, "state": self.state, "dd_count": self.dd_count(), "dd_kind": kind,
            "candle_unknown": candle_unknown,
            "rally_day": primary.day if self.state == CASH else 0,
            "rally_day_second": other.day if self.state == CASH and second is not None else None,
            "ftd_threshold": primary.threshold if self.state == CASH and primary.day else None,
            "events": events,
        }

    def _invested_step(self, bar, prev, n, events) -> None:
        sig = self._signal
        if sig is None or n <= sig["idx"]:
            return
        if n == sig["idx"] + 1 and bar.low is not None and sig["low"] is not None and bar.low < sig["low"]:
            return self._invalidate(events, "buy_invalid_next_day_low")
        if sig["gap_ref"] is not None and bar.close < sig["gap_ref"]:
            return self._invalidate(events, "buy_invalid_gap")
        if bar.high is not None and bar.high > sig["max_high"]:
            sig["max_high"] = bar.high
            sig["new_highs"] += 1
        if sig["new_highs"] >= 5 and prev is not None and bar.close < prev.close and bar.close < sig["close"]:
            return self._invalidate(events, "buy_invalid_after_new_highs")

    def _ready_step(self, bar, history, n, events) -> None:
        ready = self._ready
        if ready is None or n <= ready["idx"] or ready["low"] is None:
            return
        broke_low = bar.low is not None and bar.low < ready["low"]
        over_high = ready["high"] is not None and bar.high is not None and bar.high > ready["high"]
        if broke_low and self._climax_support(bar, history):
            self._ready = None
            return events.append("sell_void_climax_volume")
        if broke_low and over_high:
            if bar.close < ready["low"]:
                return self._sell(bar, events, "sell_signal_same_bar_close")
            self._ready = None
            events.append("sell_ready_void_same_bar_close")
        elif broke_low:
            self._sell(bar, events, "sell_signal")
        elif over_high:
            self._ready = None
            events.append("sell_ready_void_high")

    def _climax_support(self, bar, history) -> bool:
        if bar.volume is None or bar.high is None or bar.low is None or not bar.high > bar.low:
            return False
        vols = [b.volume for b in history[-(self.cfg.climax_volume_window - 1):] if b.volume is not None]
        return (bar.close - bar.low) / (bar.high - bar.low) >= 0.5 and bool(vols) and bar.volume > max(vols)

    def _sell(self, bar, events, label) -> None:
        events.append(label)
        self.state = CASH
        self._ready = None
        self._signal = None
        self._first_dd_pending = False
        for r in self._rallies:
            if r.prev is not None:
                r.reset(r.prev.low if r.prev.low is not None else r.prev.close)

    def _invalidate(self, events, label) -> None:
        events.append(label)
        self.state = CASH
        self._signal = None
        self._first_dd_pending = False
        for r in self._rallies:
            r.day, r.low = 0, None
            if r.peak_before_signal is not None:   # a failed buy does not start a new uptrend
                r.peak = max(r.peak, r.peak_before_signal)

    def _start_rally(self, r: _Rally, low, events, day: int, tag: str) -> None:
        r.day, r.low = day, low
        r.threshold = FTD_THRESHOLDS[self.cfg.ftd_threshold](r.returns)
        events.append(f"rally_day{day}{tag}")

    def _rally_step(self, r: _Rally, bar, prev, tag: str, events) -> None:
        low = bar.low if bar.low is not None else bar.close
        pos = None
        if bar.high is not None and bar.low is not None and bar.high > bar.low:
            pos = (bar.close - bar.low) / (bar.high - bar.low)
        undercut = r.day and r.low is not None and low < r.low
        if undercut and r.peak and (1 - low / r.peak) * 100.0 <= self.cfg.shallow_pct:
            events.append(f"rally_undercut_shallow{tag}")   # shallow correction: keep counting
            r.low = low
        elif undercut:
            events.append(f"rally_fail{tag}")
            r.day, r.low = 0, None
        new_low = r.anchor_low is None or low < r.anchor_low
        if new_low:
            r.anchor_low, r.anchor_idx = low, r.n
        if not r.day:
            if new_low:
                if pos is not None and pos >= 0.5:
                    self._start_rally(r, low, events, 1, tag)
            elif prev is not None and bar.close > prev.close:
                day = r.n - r.anchor_idx + 1 if self.cfg.low_day_is_day1 else 1
                self._start_rally(r, r.anchor_low, events, day, tag)
            return
        r.day += 1

    def _cash_step(self, pairs, prevs, n, events) -> None:
        max_day = self.cfg.ftd_max_day
        day_ok = price_ok = False
        for k, (r, b) in enumerate(pairs):
            prev = prevs[id(r)]
            fresh = r.day == 0
            self._rally_step(r, b, prev, "" if k == 0 else ":second", events)
            if fresh or not r.day:
                continue
            if r.day >= self.cfg.ftd_min_day and (max_day is None or r.day <= max_day):
                day_ok = True
            if r.threshold is None:   # too little history on day 1: fix it on the first known day
                r.threshold = FTD_THRESHOLDS[self.cfg.ftd_threshold](r.returns)
            if (r.threshold is not None and prev is not None and prev.volume is not None
                    and b.volume is not None and prev.close > 0
                    and (b.close - prev.close) / prev.close * 100.0 >= r.threshold and b.volume > prev.volume):
                price_ok = True
        if not (day_ok and price_ok):
            return
        bar, prev = pairs[0][1], prevs[id(pairs[0][0])]
        events.append("follow_through_buy")
        self.state = INVESTED
        gap = (getattr(bar, "open", None) is not None and prev is not None and prev.high is not None
               and bar.open > prev.high)
        self._signal = {"idx": n, "low": bar.low, "close": bar.close, "new_highs": 0,
                        "max_high": bar.high if bar.high is not None else bar.close,
                        "gap_ref": prev.close if gap else None}
        self._first_dd_pending = True
        self._ready = None
        for r, _ in pairs:
            r.day, r.low = 0, None
            r.peak_before_signal = r.peak
            r.peak = r.prev.high if r.prev.high is not None else r.prev.close


def replay(bars, config: DrkConfig = DrkConfig(), second_bars=None) -> List[dict]:
    """``second_bars``: the second index; matched to ``bars`` by date (missing dates = None)."""
    machine = DrkDirection(config)
    by_date = {b.date: b for b in second_bars} if second_bars else {}
    return [machine.feed(bar, by_date.get(bar.date)) for bar in bars]
