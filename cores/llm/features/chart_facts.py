"""Deterministic chart facts for the insight image (display only, no trading effect).

Every line and number drawn on the image comes from here: computed from the same
daily bars the chart shows, with the base/pivot rule the re-entry logic uses
(``prism_core.pivot_reentry``). The vision model only names the pattern and writes
the commentary; it supplies no drawn number.

A value that cannot be computed is ``None`` (unknown), never 0.
"""

from __future__ import annotations

import logging
from datetime import datetime
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

MIN_BASE_BARS = 15        # a shorter consolidation is shown as a pullback, not a base
BREAKOUT_LOOKBACK = 15    # sessions to look back for a base that price has since cleared
HIGH_WINDOW = 252         # 52 weeks of sessions
MIN_HIGH_BARS = 200       # fewer bars than this: the 52-week values stay unknown
_TZ = {"KR": "Asia/Seoul", "US": "America/New_York"}


def market_key(market) -> str:
    """'US' for a US hint, otherwise 'KR' (KOSPI/KOSDAQ/None)."""
    is_us = isinstance(market, str) and market.strip().lower() in ("us", "usa", "united states")
    return "US" if is_us else "KR"


def _mean(values):
    values = [v for v in values if v == v]
    return sum(values) / len(values) if values else None


def compute_chart_facts(df, market=None, *, today=None) -> dict | None:
    """Facts for the last bar of *df* (columns Open/High/Low/Close/Volume, optional RS).

    ``state`` is one of:
      base      a base of MIN_BASE_BARS+ sessions is forming under its pivot
      breakout  price cleared such a base's pivot within BREAKOUT_LOOKBACK sessions
      pullback  a shorter consolidation under a recent high
      none      no base by the rule (``none_reason``: 'trend' or 'deep')
    Returns None when there are too few bars or on any error. Never raises.
    """
    try:
        from prism_core import pivot_reentry as PR

        mk, n = market_key(market), len(df)
        if n < PR.BASE_MIN_BARS + PR.PIVOT_MIN_AGE:
            return None
        H, L, C, V = (df[c].astype(float).tolist() for c in ("High", "Low", "Close", "Volume"))
        dates = [d.date() for d in df.index]
        bars = [{"date": dates[i], "high": H[i], "low": L[i], "close": C[i], "volume": V[i]} for i in range(n)]
        price = C[-1]
        # Today's bar may still be forming, so volume facts use completed sessions only.
        last_partial = dates[-1] == (today or datetime.now(ZoneInfo(_TZ[mk])).date())
        done = n - 1 if last_partial else n

        facts = {"market": mk, "n": n, "price": price, "as_of": dates[-1], "state": "none",
                 "max_depth": PR.MAX_DEPTH[mk], "buy_zone": PR.BUY_ZONE, "stop_cap": PR.STOP_CAP,
                 "follow_through_volume": PR.FOLLOW_THROUGH_VOLUME,
                 "trend_ok": PR.trend_ok(bars, n)}   # the pivot rule's own trend gate (None = too few bars)

        base, state, breakout_idx = PR.find_pivot(bars, n, mk), "base", None
        if base is None or base["base_bars"] < MIN_BASE_BARS:
            short, base, state = base, None, "none"
            for k in range(1, min(BREAKOUT_LOOKBACK, n - 1) + 1):
                prior = PR.find_pivot(bars, n - k, mk)
                if prior and prior["base_bars"] >= MIN_BASE_BARS and H[n - k] > prior["pivot"]:
                    base, state, breakout_idx = prior, "breakout", n - k
                    break
            if base is None and short is not None:
                base, state = short, "pullback"
        facts["state"] = state

        if base is not None:
            pivot = base["pivot"]
            pivot_idx = n - 1 - dates[::-1].index(base["pivot_date"])
            facts.update(pivot=pivot, pivot_idx=pivot_idx, base_low=base["base_low"], depth=base["depth"],
                         base_bars=base["base_bars"], base_end_idx=breakout_idx if breakout_idx is not None else n - 1,
                         dist_to_pivot=price / pivot - 1, buy_limit=pivot * (1 + PR.BUY_ZONE),
                         stop_ref=pivot * (1 - PR.STOP_CAP))
        else:
            window = bars[max(0, n - PR.BASE_MAX_BARS):]
            k = max(range(len(window)), key=lambda j: (window[j]["high"], -j))
            high, after = window[k]["high"], window[k + 1:]
            drawdown = (min(b["low"] for b in after) / high - 1) if after else 0.0
            facts.update(none_reason="deep" if -drawdown > PR.MAX_DEPTH[mk] else "trend",
                         recent_high=high, recent_high_age=len(after), drawdown=drawdown)

        if breakout_idx is not None:
            avg = _mean(V[max(0, breakout_idx - 20):breakout_idx])
            complete = breakout_idx < done
            facts.update(breakout_idx=breakout_idx, breakout_days=n - breakout_idx,
                         breakout_volume=(V[breakout_idx] / avg) if complete and avg else None)

        if n >= MIN_HIGH_BARS:
            high252 = max(H[-HIGH_WINDOW:])
            facts.update(high252=high252, dist_high252=price / high252 - 1)
        for win in (20, 50):
            ma = _mean(C[-win:]) if n >= win else None
            facts[f"ma{win}"] = ma
            facts[f"dist_ma{win}"] = (price / ma - 1) if ma else None
        v10, v50 = _mean(V[max(0, done - 10):done]), _mean(V[max(0, done - 50):done])
        facts["volume_dryup"] = (v10 / v50) if done >= 50 and v10 and v50 else None   # no trading = unknown

        rs = [float(v) for v in df["RS"].tolist()] if "RS" in getattr(df, "columns", []) else []
        rs = [v for v in rs if v == v]
        if len(rs) >= 64 and rs[-64] > 0:
            facts["rs_3m"] = rs[-1] / rs[-64] - 1
        if len(rs) >= MIN_HIGH_BARS:
            facts["rs_new_high"] = rs[-1] >= max(rs[-HIGH_WINDOW:]) * 0.995
        return facts
    except Exception as exc:  # noqa: BLE001 - display helper, never breaks the batch
        logger.warning("[INSIGHT_IMAGE] chart facts failed: %s", exc)
        return None
