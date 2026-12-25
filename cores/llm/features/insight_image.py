# insight_image.py

"""
Annotated insight-image renderer (display only, OFF-gated, no trading effect).

What is drawn where:
- Lines, boxes and every number come from ``chart_facts.compute_chart_facts``:
  computed from the daily bars the chart shows, with the base/pivot rule the
  re-entry logic uses. The base box sits on the real base (pivot day to its end,
  base low to pivot), not on a guessed span.
- The vision model (:class:`~cores.llm.features.buy_quality.BaseAnalysis`) only
  names the pattern and writes the commentary. None of its numbers is drawn.
- The caption band lists the computed checks one per row, then the model's read.

The incoming mplfinance figure (price / volume / RS) is restyled dark, zoomed to
the base, and re-stacked above a caption band.

Public API::

    img = render_insight_image(daily_fig, analysis, ticker=..., company_name=...,
                               price_min=..., price_max=..., ohlc_df=..., facts=...)
    img = await build_insight_image_for(ticker, company_name)  # one vision call

Never raises to the caller; any failure returns None. Korean font comes from
cores.stock_chart (KOREAN_FONT_PROP).
"""

from __future__ import annotations

import logging
import textwrap

from cores.llm.capabilities import vision_available
from cores.llm.features.buy_quality import BaseAnalysis
from cores.llm.features.chart_facts import compute_chart_facts, market_key

logger = logging.getLogger(__name__)

# --- Dark card palette. Roles are told apart by shape/label too, not by red vs green. --- #
_BG = "#0b0e14"          # figure background
_PANEL = "#0f1320"       # axes panel background
_GRID = "#1e2636"        # gridlines
_TXT = "#d6deeb"         # primary text
_TXT_DIM = "#8b97b0"     # secondary text
_GOLD = "#e5c07b"        # pivot, base box, buy zone
_BLUE = "#5aa9e6"        # 20-day average, met-check mark
_VIOLET = "#c792ea"      # 50-day average, RS line
_STOP = "#ff9e64"        # stop reference (dashed)
_COLOR_TRADE_BUY = "#3fb950"    # past-trade buy marker (▲)
_COLOR_TRADE_SELL = "#f85149"   # past-trade sell marker (▼)

_DISCLAIMER = "※ 선과 숫자는 일봉 자료로 계산한 값, 패턴 이름과 해설은 AI 판독입니다. 분석 의견이며 투자 조언이 아닙니다."

# Korean labels for the enum fields (numeric/enum stay as data; we map here for
# display only). Anything unmapped falls back to the raw value.
_BASE_TYPE_KO = {
    "cup-handle": "컵앤핸들",
    "cup-with-handle": "컵앤핸들",
    "flat": "플랫 베이스",
    "double-bottom": "더블바텀",
    "high-tight-flag": "하이트 플래그",
    "ascending": "상승 베이스",
    "saucer": "소서 베이스",
    "none": "베이스 없음",
    "faulty": "부적합/결함",
}
_VERDICT_KO = {
    "proper": "적합",
    "faulty": "부적합/결함",
}


def _format_price(value: float, *, symbol: str = "₩", decimals: int = 0) -> str:
    """Format a price with the given currency symbol/precision.

    KR uses ``₩72,500`` (no decimals); US uses ``$189.76`` (2 decimals).
    """
    try:
        return f"{symbol}{value:,.{decimals}f}"
    except Exception:  # noqa: BLE001
        return f"{symbol}{value}"


def _format_won(value: float) -> str:
    """Backward-compatible KR (won) formatter."""
    return _format_price(value, symbol="₩", decimals=0)


def _ko_base_type(value: str) -> str:
    return _BASE_TYPE_KO.get(str(value), str(value))


def _ko_verdict(value: str) -> str:
    return _VERDICT_KO.get(str(value), str(value))


def _classify_axes(fig):
    """Best-effort split of an mplfinance O'Neil fig into (price, volume, rs).

    The O'Neil daily fig is candles+volume via ``mpf.plot(panel_ratios=(4,1))``
    (so ``axes[0]``=price, a later axes=volume) plus an RS axes added LAST by
    ``_add_rs_panel`` as a thin bottom strip. We pick:
      - price  = axes[0]
      - rs     = the LAST axes (added after mpf), if there are >= 3 axes
      - volume = the shortest remaining axes (the 1-ratio volume panel)
    Returns (price_ax, volume_ax_or_None, rs_ax_or_None). Robust to the simple
    single-axes test figures (returns price only).
    """
    axes = [a for a in getattr(fig, "axes", []) if a is not None]
    if not axes:
        return None, None, None
    price_ax = axes[0]
    rs_ax = None
    volume_ax = None
    others = axes[1:]
    if len(axes) >= 3:
        rs_ax = axes[-1]
        others = axes[1:-1]
    if others:
        # The volume panel is the shortest of the remaining axes.
        def _h(a):
            try:
                return a.get_position().height
            except Exception:  # noqa: BLE001
                return 1.0
        volume_ax = min(others, key=_h)
    return price_ax, volume_ax, rs_ax


def _apply_premium_theme(fig, axes_list, *, font_prop=None) -> None:
    """Restyle the (light) mplfinance figure into a premium dark 'card' in-place.

    Candle/MA colours set at plot time read well on the dark panel; we only
    repaint backgrounds, spines, ticks and gridlines. Never raises.
    """
    try:
        fig.patch.set_facecolor(_BG)
        for ax in axes_list:
            if ax is None:
                continue
            ax.set_facecolor(_PANEL)
            ax.tick_params(colors=_TXT_DIM, labelsize=8)
            for spine in ax.spines.values():
                spine.set_color(_GRID)
            ax.grid(True, color=_GRID, alpha=0.55, linewidth=0.6)
            try:
                ax.yaxis.label.set_color(_TXT_DIM)
                ax.xaxis.label.set_color(_TXT_DIM)
            except Exception:  # noqa: BLE001
                pass
            if ax.get_title():
                ax.title.set_color(_TXT)
        try:
            if getattr(fig, "_suptitle", None) is not None:
                fig._suptitle.set_color(_TXT)
        except Exception:  # noqa: BLE001
            pass
    except Exception as exc:  # noqa: BLE001
        logger.warning("[INSIGHT_IMAGE] theme failed: %s", exc)


def _draw_trade_markers(price_ax, trades, *, price_min, price_max,
                        font_prop=None) -> None:
    """Plot past buy/sell markers on the price axis. Best-effort, never raises.

    *trades* is a list of ``(x, price, side)`` tuples where ``x`` is the
    mplfinance candle-index position (float) and ``side`` is ``"buy"`` /
    ``"sell"``. Buys render as a green ▲ below the trade price, sells as a red
    ▼ above it. A tiny legend is added. Markers whose price falls outside the
    visible band are dropped (the trade may pre-date the visible window).
    """
    try:
        if not trades:
            return
        xmin, xmax = price_ax.get_xlim()
        pad = (price_max - price_min) * 0.02
        drew_buy = drew_sell = False
        for x, price, side in trades:
            try:
                xf = float(x)
                pf = float(price)
            except (TypeError, ValueError):
                continue
            if not (xmin <= xf <= xmax):
                continue
            if not (price_min <= pf <= price_max):
                continue
            if side == "buy":
                price_ax.scatter(
                    [xf], [pf - pad], marker="^", s=130,
                    color=_COLOR_TRADE_BUY, edgecolors="#0b0e14",
                    linewidths=0.8, zorder=9,
                    label=("과거 매수" if not drew_buy else None))
                drew_buy = True
            else:
                price_ax.scatter(
                    [xf], [pf + pad], marker="v", s=130,
                    color=_COLOR_TRADE_SELL, edgecolors="#0b0e14",
                    linewidths=0.8, zorder=9,
                    label=("과거 매도" if not drew_sell else None))
                drew_sell = True
        if drew_buy or drew_sell:
            leg = price_ax.legend(loc="lower right", bbox_to_anchor=(1.0, 1.0), ncol=4, fontsize=9,
                                  frameon=False, borderaxespad=0.15, labelcolor=_TXT)
            if leg is not None and font_prop is not None:
                for txt in leg.get_texts():
                    txt.set_fontproperties(font_prop)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[INSIGHT_IMAGE] trade markers failed: %s", exc)


def _fig_to_jpeg(fig, *, dpi: int = 110) -> bytes | None:
    """Render a matplotlib figure to JPEG bytes; closes the figure. None on error."""
    try:
        from io import BytesIO

        import matplotlib.pyplot as plt

        buffer = BytesIO()
        # No bbox_inches='tight' here: our explicit band positions ARE the
        # layout, and 'tight' would re-crop/undo the careful spacing.
        fig.savefig(buffer, format="jpg", dpi=dpi)
        plt.close(fig)
        buffer.seek(0)
        data = buffer.getvalue()
        return data if data else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("[INSIGHT_IMAGE] fig->jpeg failed: %s", exc)
        try:
            import matplotlib.pyplot as plt

            plt.close(fig)
        except Exception:  # noqa: BLE001
            pass
        return None


def _map_trades_to_x(events, ohlc_df):
    """Map each TradeEvent date to its nearest mplfinance candle-index position.

    mplfinance (default ``show_nontrading=False``) plots candle ``i`` at integer
    x-position ``i`` where ``i`` indexes ``ohlc_df``. We map each trade date to
    the position of the nearest df date. Returns a list of ``(x, price, side)``
    tuples. Best-effort; returns ``[]`` on any error.
    """
    try:
        if ohlc_df is None or len(ohlc_df) == 0 or not events:
            return []
        import pandas as pd

        idx = ohlc_df.index
        if not isinstance(idx, pd.DatetimeIndex):
            idx = pd.to_datetime(idx)
        idx_norm = idx.normalize()
        out = []
        for ev in events:
            try:
                ts = pd.Timestamp(ev.date).normalize()
            except Exception:  # noqa: BLE001
                continue
            # Nearest candle position by absolute day distance.
            pos = int((idx_norm - ts).map(lambda d: abs(d.days)).values.argmin())
            out.append((float(pos), float(ev.price), ev.side))
        return out
    except Exception as exc:  # noqa: BLE001
        logger.warning("[INSIGHT_IMAGE] trade x-mapping failed: %s", exc)
        return []




# --------------------------------------------------------------------------- #
# Computed checks as text (one source for the caption, the header and the      #
# grounding context given to the vision model)                                 #
# --------------------------------------------------------------------------- #
def _weeks(bars: int) -> str:
    return f"{round(bars / 5)}주" if bars >= 8 else f"{bars}일"


def _side(ratio: float) -> str:
    return f"{'위' if ratio >= 0 else '아래'} {abs(ratio) * 100:.1f}%"


def state_text(facts: dict) -> str:
    """One-line headline of where the price stands against its base."""
    state = facts["state"]
    if state == "base":
        return f"베이스 {_weeks(facts['base_bars'])} · 피벗까지 {-facts['dist_to_pivot'] * 100:.1f}%"
    if state == "breakout":
        return f"피벗 돌파 {facts['breakout_days']}일째 · 피벗 대비 {facts['dist_to_pivot'] * 100:+.1f}%"
    if state == "pullback":
        return f"고점 뒤 조정 {facts['base_bars']}일째 · 고점 대비 {facts['dist_to_pivot'] * 100:+.1f}%"
    if facts.get("none_reason") == "deep":
        return f"깊은 조정 · 고점에서 저점까지 {facts['drawdown'] * 100:+.0f}%"
    return "베이스 없이 고점을 높이는 중"


def fact_rows(facts: dict, fmt) -> list[tuple[bool | None, str, str]]:
    """Caption rows ``(met, label, value)``; ``met`` None = a value with no pass/fail reading.

    A row whose inputs are unknown is left out rather than filled with a guess.
    """
    rows, state = [], facts["state"]
    limit = f"+{facts['buy_zone'] * 100:.0f}%"
    if state in ("base", "breakout"):
        rows.append((None, "베이스", f"{_weeks(facts['base_bars'])} · 깊이 {facts['depth'] * 100:.0f}% · "
                                    f"피벗 {fmt(facts['pivot'])}"))
    elif state == "pullback":
        rows.append((None, "베이스", f"없음 — 최근 고점 {fmt(facts['pivot'])} 뒤 {facts['base_bars']}일째 조정"
                                    f"(깊이 {facts['depth'] * 100:.0f}%)"))
    elif facts.get("none_reason") == "deep":
        rows.append((None, "베이스", f"없음 — 최근 고점에서 저점까지 {facts['drawdown'] * 100:+.0f}%, "
                                    f"기준({facts['max_depth'] * 100:.0f}% 이내)보다 깊음"))
    else:
        age = facts["recent_high_age"]
        rows.append((None, "베이스", "없음 — 쉬는 구간 없이 고점을 높이는 중(최근 고점 "
                                    + (f"{age}일 전)" if age else "오늘)")))

    dist = facts.get("dist_to_pivot")
    if state == "base":
        ready = -dist <= facts["buy_zone"]
        rows.append((ready, "매수 위치", f"피벗까지 {-dist * 100:.1f}% 남음" + (" — 돌파 대기 구간" if ready else "")))
    elif state == "breakout":
        head = f"돌파 {facts['breakout_days']}일째 · "
        if dist < 0:
            rows.append((False, "매수 위치", head + f"피벗 아래로 되밀림 {dist * 100:.1f}%"))
        else:
            inside = dist <= facts["buy_zone"]
            rows.append((inside, "매수 위치", head + f"피벗 대비 {dist * 100:+.1f}% — 매수 한도({limit}) "
                                              + ("안" if inside else "초과")))
    elif state == "pullback":
        rows.append((None, "매수 위치", f"최근 고점까지 {-dist * 100:.1f}%"))

    if facts.get("dist_ma50") is not None:
        value = f"50일선 {_side(facts['dist_ma50'])}"
        if facts.get("dist_ma20") is not None:
            value += f" · 20일선 {_side(facts['dist_ma20'])}"
        rows.append((facts.get("trend_ok"), "추세", value))
    if facts.get("dist_high252") is not None:
        d = facts["dist_high252"]
        rows.append((None, "52주 고가", "52주 신고가 부근" if d >= -0.005 else f"고가 대비 {d * 100:+.1f}%"))

    if state == "breakout":
        ratio = facts.get("breakout_volume")
        if ratio is None:
            rows.append((None, "거래량", "돌파일 거래량은 장 마감 뒤 확인"))
        else:
            rows.append((ratio >= facts["follow_through_volume"], "거래량", f"돌파일 거래량이 20일 평균의 {ratio:.1f}배"))
    elif facts.get("volume_dryup") is not None:
        ratio = facts["volume_dryup"]
        rows.append(((ratio < 1.0) if state == "base" else None, "거래량", f"최근 10일 평균이 50일 평균의 {ratio:.2f}배"
                                         + (" (거래 늘어남)" if ratio >= 1.0 else " (조정 중 거래 감소)" if state in ("base", "pullback")
                                            else " (거래 줄어듦)")))

    if facts.get("rs_3m") is not None:
        value, high = f"지수 대비 3개월 {round(facts['rs_3m'] * 100):+d}%", facts.get("rs_new_high")
        if high is not None:
            value += " · RS선 52주 신고가" if high else " · RS선 신고가 아님"
        rows.append((high, "상대강도", value))
    return rows


def facts_context(facts: dict, fmt) -> str:
    """Grounding text for the vision call so its commentary cannot contradict the drawn numbers."""
    lines = [f"- {label}: {value}" for _, label, value in fact_rows(facts, fmt)]
    return ("아래는 가격 자료로 직접 계산한 값입니다. rationale 에 숫자를 쓸 때는 이 값만 쓰고, 이 값과 어긋나는 "
            "서술은 하지 않습니다. 패턴 유형·핸들·타이트함은 차트에서 판독합니다.\n"
            + "\n".join(lines) + f"\n- 현재가: {fmt(facts['price'])}")


def _ai_line(analysis: BaseAnalysis, facts: dict | None = None) -> str:
    """The model's own read. It also sees the weekly chart, so it may name a base the daily rule does not."""
    line = (f"AI 패턴 판독: {_ko_base_type(analysis.base_type)} · {_ko_verdict(analysis.proper_or_faulty)} · "
            f"품질 {analysis.quality_score}/100")
    differs = facts is not None and facts["state"] in ("none", "pullback") and analysis.base_type not in ("none", "faulty")
    return line + (" (주봉까지 본 판독 — 위 일봉 계산과 다름)" if differs else "")


# --------------------------------------------------------------------------- #
# Drawing                                                                      #
# --------------------------------------------------------------------------- #
def _text_kw(font_prop, **kw) -> dict:
    if font_prop is not None:
        kw["fontproperties"] = font_prop
    return kw


def _draw_averages(price_ax, volume_ax, df, *, font_prop) -> None:
    """Replace the chart's own average lines with the two the sell/re-entry rules read."""
    for line in list(price_ax.lines):
        line.remove()
    xs, close = list(range(len(df))), df["Close"]
    for window, color, width, name in ((20, _BLUE, 1.1, "20일선"), (50, _VIOLET, 1.9, "50일선")):
        price_ax.plot(xs, close.rolling(window).mean().values, color=color, linewidth=width, zorder=3.5, label=name)
    legend = price_ax.legend(loc="lower right", bbox_to_anchor=(1.0, 1.0), ncol=4, fontsize=9, frameon=False,
                             borderaxespad=0.15, labelcolor=_TXT, prop=font_prop)
    legend.set_zorder(8)
    if volume_ax is not None:
        volume_ax.plot(xs, df["Volume"].rolling(50).mean().values, color=_TXT_DIM, linewidth=1.0, zorder=4)
        volume_ax.text(0.0, 1.04, "거래량 (선 = 50일 평균)", transform=volume_ax.transAxes,
                       **_text_kw(font_prop, color=_TXT_DIM, fontsize=8.5, va="bottom", ha="left", zorder=6))
        volume_ax.set_ylabel("")
        for bar in volume_ax.patches:
            bar.set_alpha(0.6)


def _draw_rs(rs_ax, df, facts, *, font_prop) -> None:
    """Redraw the RS line on the candle x-positions; mark the last point only when it is a 52-week high."""
    if rs_ax is None or "RS" not in df.columns:
        return
    rs_ax.clear()
    rs_ax.plot(list(range(len(df))), df["RS"].values, color=_VIOLET, linewidth=1.4, zorder=3)
    if facts.get("rs_new_high"):
        rs_ax.scatter([len(df) - 1], [float(df["RS"].dropna().iloc[-1])], marker="^", s=80, color=_BLUE, zorder=5)
    rs_ax.text(0.0, 1.04, "상대강도 (종목 ÷ 지수, 오를수록 지수보다 강함)", transform=rs_ax.transAxes,
               **_text_kw(font_prop, color=_TXT_DIM, fontsize=8.5, va="bottom", ha="left", zorder=6))


def _entry_near(facts) -> bool:
    """Buy limit and stop reference are shown only once price is at the pivot or within reach of it."""
    state = facts["state"]
    return state == "breakout" or (state == "base" and -facts["dist_to_pivot"] <= facts["buy_zone"])


def _zoom(price_ax, volume_ax, rs_ax, df, facts) -> tuple[float, float]:
    """Show about six months, widened to hold the whole base, with room on the right for labels.

    Returns the new (ymin, ymax) of the price axis.
    """
    n = len(df)
    start = min(n - 130, facts.get("pivot_idx", n) - 15)
    start = max(0, n - 260, start)
    xlim = (start - 0.5, n - 1 + max(18, int((n - start) * 0.21)))
    window = df.iloc[start:]
    levels = [float(window["Low"].min()), float(window["High"].max())]
    if _entry_near(facts):
        levels += [facts["buy_limit"], facts["stop_ref"]]
    low, high = min(levels), max(levels)
    margin = (high - low) * 0.05 or high * 0.02
    months = [i for i in range(max(start, 1), n) if df.index[i].month != df.index[i - 1].month]
    panels = [ax for ax in (price_ax, volume_ax, rs_ax) if ax is not None]
    for ax in panels:
        ax.set_xlim(*xlim)
        ax.set_xticks(months)
        ax.set_xticklabels([f"{df.index[i]:%y.%m}" for i in months], rotation=0, ha="center")
        ax.tick_params(axis="x", labelbottom=ax is panels[-1])
    price_ax.set_ylim(low - margin, high + margin)
    if volume_ax is not None:
        volume_ax.set_ylim(0, float(window["Volume"].max()) * 1.2)
    if rs_ax is not None and "RS" in df.columns and window["RS"].notna().any():
        lo, hi = float(window["RS"].min()), float(window["RS"].max())
        pad = (hi - lo) * 0.15 or 1.0
        rs_ax.set_ylim(lo - pad, hi + pad)
    return low - margin, high + margin


def _draw_right_labels(price_ax, labels, x, *, font_prop) -> None:
    """Price tags in the right margin, pushed apart so they never overlap; lines stay at the true price."""
    low, high = price_ax.get_ylim()
    gap, ys = (high - low) * 0.047, []
    for y, _, _ in sorted(labels):
        ys.append(max(y, ys[-1] + gap) if ys else max(y, low + gap * 0.6))
    overflow = (ys[-1] - (high - gap * 0.6)) if ys else 0
    if overflow > 0:
        ys = [y - overflow for y in ys]
    for (_, text, color), y in zip(sorted(labels), ys):
        price_ax.text(x, y, text, **_text_kw(
            font_prop, color=color, fontsize=9.5, fontweight="bold", va="center", ha="left", zorder=9,
            bbox=dict(boxstyle="round,pad=0.25", facecolor=_PANEL, edgecolor=color, linewidth=0.8, alpha=0.95)))


def _draw_structure(price_ax, facts, analysis, *, fmt, font_prop) -> None:
    """Base box on the real base, pivot line, buy zone, stop reference, 52-week high and price tags."""
    from matplotlib.patches import Rectangle

    state, n = facts["state"], facts["n"]
    x_right = price_ax.get_xlim()[1]
    labels = [(facts["price"], f"현재 {fmt(facts['price'])}", _TXT)]
    pivot = facts.get("pivot")
    if pivot is not None:
        x0, x1 = facts["pivot_idx"], facts["base_end_idx"]
        price_ax.plot([x0, x_right], [pivot, pivot], color=_GOLD, linewidth=1.6, zorder=5)
        labels.append((pivot, f"{'피벗' if state != 'pullback' else '최근 고점'} {fmt(pivot)}", _GOLD))
        if state != "pullback":
            low = facts["base_low"]
            price_ax.add_patch(Rectangle((x0, low), x1 - x0, pivot - low, facecolor=_GOLD, alpha=0.07,
                                         linewidth=0, zorder=2.4))
            price_ax.add_patch(Rectangle((x0, low), x1 - x0, pivot - low, facecolor="none", edgecolor=_GOLD,
                                         linewidth=1.1, linestyle=(0, (5, 3)), alpha=0.7, zorder=3))
            named = analysis.base_type not in ("none", "faulty")
            tag = (f"{_ko_base_type(analysis.base_type) if named else '베이스'} · {_weeks(facts['base_bars'])} · "
                   f"깊이 {facts['depth'] * 100:.0f}%")
            # Above the pivot line and ending at the base's right edge: no candle of the base reaches there.
            price_ax.annotate(tag, (x1, pivot), xytext=(-2, 5), textcoords="offset points", **_text_kw(
                font_prop, color=_GOLD, fontsize=9.5, fontweight="bold", va="bottom", ha="right", zorder=7,
                bbox=dict(boxstyle="round,pad=0.3", facecolor=_PANEL, edgecolor=_GOLD, linewidth=0.8, alpha=0.92)))
        if _entry_near(facts):   # buy zone (pivot to the chase limit) and stop reference, right of the base
            price_ax.fill_between([x1, x_right], pivot, facts["buy_limit"], color=_GOLD, alpha=0.13,
                                  linewidth=0, zorder=2.2)
            price_ax.plot([x1, x_right], [facts["stop_ref"]] * 2, color=_STOP, linewidth=1.2,
                          linestyle=(0, (4, 3)), zorder=4)
            labels.append((facts["buy_limit"], f"매수 한도 +{facts['buy_zone'] * 100:.0f}% {fmt(facts['buy_limit'])}", _GOLD))
            labels.append((facts["stop_ref"], f"손절 -{facts['stop_cap'] * 100:.0f}% {fmt(facts['stop_ref'])}", _STOP))
        if state == "breakout":
            price_ax.axvline(facts["breakout_idx"], color=_GOLD, linestyle=":", linewidth=1.0, alpha=0.7, zorder=3)

    high = facts.get("high252")
    low_y, high_y = price_ax.get_ylim()
    if high is not None and low_y < high < high_y and (pivot is None or abs(high / pivot - 1) > 0.01):
        price_ax.plot([price_ax.get_xlim()[0], x_right], [high, high], color=_TXT_DIM, linewidth=0.9,
                      linestyle=":", zorder=3)
        labels.append((high, f"52주 고가 {fmt(high)}", _TXT_DIM))
    _draw_right_labels(price_ax, labels, n - 1 + 1.5, font_prop=font_prop)


def _layout(fig, price_ax, volume_ax, rs_ax, *, header, sub, chip, rows, analysis, facts, font_prop) -> None:
    """Re-stack the panels under a header and above the caption band (figure 12 x 14 in)."""
    fig.set_size_inches(12, 14, forward=True)
    left, width = 0.07, 0.86
    if volume_ax is not None and rs_ax is not None:
        boxes, cap_top = ((0.515, 0.415), (0.425, 0.075), (0.335, 0.075)), 0.293
    elif volume_ax is not None:
        boxes, cap_top = ((0.520, 0.410), (0.410, 0.095), None), 0.380
    else:
        boxes, cap_top = ((0.470, 0.460), None, None), 0.430
    for ax, box in zip((price_ax, volume_ax, rs_ax), boxes):
        if ax is not None and box is not None:
            ax.set_position((left, box[0], width, box[1]))
    price_ax.set_ylabel("")

    if getattr(fig, "_suptitle", None) is not None:
        fig._suptitle.set_text("")
    fig.text(left, 0.972, header, **_text_kw(font_prop, color=_TXT, fontsize=18, fontweight="bold", va="center", ha="left"))
    fig.text(left, 0.948, sub, **_text_kw(font_prop, color=_TXT_DIM, fontsize=10, va="center", ha="left"))
    if chip:
        fig.text(left + width, 0.966, chip, **_text_kw(
            font_prop, color=_BG, fontsize=12.5, fontweight="bold", va="center", ha="right",
            bbox=dict(boxstyle="round,pad=0.45", facecolor=_GOLD, edgecolor="none")))

    cap = fig.add_axes([left, 0.020, width, cap_top - 0.020])
    cap.set_facecolor(_PANEL)
    for spine in cap.spines.values():
        spine.set_color(_GRID)
    cap.set_xticks([])
    cap.set_yticks([])

    def put(x, y, text, **kw):
        cap.text(x, y, text, transform=cap.transAxes, **_text_kw(font_prop, **{"va": "top", "ha": "left", **kw}))

    y, step = 0.935, 0.083
    for met, label, value in rows:
        mark = "●" if met else "○" if met is not None else "·"
        put(0.018, y, mark, color=_BLUE if met else _TXT_DIM, fontsize=12)
        put(0.047, y, label, color=_TXT_DIM, fontsize=11.5)
        put(0.170, y, value, color=_TXT, fontsize=11.5)
        y -= step
    if rows:
        put(0.982, 0.935, "● 충족  ○ 미충족", color=_TXT_DIM, fontsize=9, ha="right")
        cap.plot([0.018, 0.982], [y + 0.018, y + 0.018], color=_GRID, linewidth=1.0, transform=cap.transAxes)
        y -= 0.02
    put(0.018, y, _ai_line(analysis, facts), color=_GOLD, fontsize=11.5, fontweight="bold")
    rationale = (analysis.rationale or "").strip().replace("\n", " ")
    if rationale:
        put(0.018, y - step, textwrap.fill(rationale, width=64), color=_TXT, fontsize=11, linespacing=1.5)
    put(0.018, 0.070, _DISCLAIMER, color=_TXT_DIM, fontsize=9)


def render_insight_image(
    daily_fig,
    analysis: BaseAnalysis,
    *,
    ticker: str,
    company_name: str | None = None,
    price_min: float,
    price_max: float,
    currency_symbol: str = "₩",
    price_decimals: int = 0,
    trades=None,
    ohlc_df=None,
    facts: dict | None = None,
) -> bytes | None:
    """Restyle the DAILY chart, draw the computed structure on it and add the caption band.

    Args:
        daily_fig:    Figure from create_oneil_daily_chart (``axes[0]`` = price axis).
        analysis:     The model's read; only its pattern name, verdict, score and commentary are shown.
        price_min/price_max: Visible price band, used for trade markers when no zoom is applied.
        trades:       Optional ``(x, price, side)`` past-trade tuples (x = candle index).
        ohlc_df:      The plotted bars (position i <-> candle i). With *facts*, enables every overlay.
        facts:        ``compute_chart_facts`` result. Without it only the themed chart and the
                      model's read are shown: nothing is drawn from the model's own numbers.

    Returns JPEG bytes, or None on any failure. Never raises.
    """
    try:
        import matplotlib.pyplot as plt  # noqa: F401  (ensure backend import)

        if daily_fig is None or not getattr(daily_fig, "axes", None):
            logger.warning("[INSIGHT_IMAGE] no price axis on figure for %s", ticker)
            return None
        price_ax, volume_ax, rs_ax = _classify_axes(daily_fig)
        if price_ax is None:
            return None
        try:
            from cores.stock_chart import KOREAN_FONT_PROP as font_prop
        except Exception:  # noqa: BLE001
            font_prop = None

        def fmt(value):
            return _format_price(value, symbol=currency_symbol, decimals=price_decimals)

        rows, chip, sub = [], "", "일봉"
        drawable = facts is not None and ohlc_df is not None and len(ohlc_df) == facts["n"]
        if drawable:
            _draw_averages(price_ax, volume_ax, ohlc_df, font_prop=font_prop)
            _draw_rs(rs_ax, ohlc_df, facts, font_prop=font_prop)
        _apply_premium_theme(daily_fig, [price_ax, volume_ax, rs_ax], font_prop=font_prop)
        if drawable:
            price_min, price_max = _zoom(price_ax, volume_ax, rs_ax, ohlc_df, facts)
            _draw_structure(price_ax, facts, analysis, fmt=fmt, font_prop=font_prop)
            rows, chip = fact_rows(facts, fmt), state_text(facts)
            sub = f"일봉 · {facts['as_of']:%Y-%m-%d} 기준"
        if trades:
            _draw_trade_markers(price_ax, trades, price_min=price_min, price_max=price_max, font_prop=font_prop)

        _layout(daily_fig, price_ax, volume_ax, rs_ax, header=f"{company_name or ''} ({ticker})".strip(),
                sub=sub, chip=chip, rows=rows, analysis=analysis, facts=facts if drawable else None, font_prop=font_prop)
        return _fig_to_jpeg(daily_fig)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[INSIGHT_IMAGE] render failed for %s: %s", ticker, exc)
        return None


async def build_insight_image_for(
    ticker: str,
    company_name: str | None = None,
    *,
    market: str | None = None,
) -> bytes | None:
    """Produce the annotated insight image for *ticker* with ONE vision call.

    Order: daily chart -> computed facts -> vision read grounded on those facts
    (plus the ticker's past trades) -> render. Gated on vision_available(); any
    failure returns None — never raises.
    """
    if not vision_available():
        return None
    is_us = market_key(market) == "US"
    daily_fig = None
    try:
        from cores.stock_chart import create_oneil_daily_chart

        chart_out = create_oneil_daily_chart(ticker, company_name=company_name, market=market, return_df=True)
        daily_fig, ohlc_df = chart_out if isinstance(chart_out, tuple) else (chart_out, None)
        if daily_fig is None or not getattr(daily_fig, "axes", None):
            return None
        facts = compute_chart_facts(ohlc_df, market) if ohlc_df is not None else None

        # Plain "$" for the model; "\\$" on the figure, where a bare "$" starts mathtext.
        symbol, decimals = ("$", 2) if is_us else ("₩", 0)
        context = [facts_context(facts, lambda v: _format_price(v, symbol=symbol, decimals=decimals))] if facts else []
        trade_events = []
        try:
            from cores.llm.features.trade_history import get_trade_events, summarize_trades

            trade_events = get_trade_events(ticker, market=market)
            if trade_events:
                context.append(summarize_trades(trade_events, currency_symbol=symbol, price_decimals=decimals))
        except Exception as exc:  # noqa: BLE001 - trade history is optional
            logger.warning("[INSIGHT_IMAGE] trade-history lookup failed for %s: %s", ticker, exc)
            trade_events = []

        from cores.llm.features.buy_quality import analyze_base_oneil

        analysis = await analyze_base_oneil(
            ticker, company_name=company_name, market=market,
            extra_context="\n".join(c for c in context if c) or None,
        )
        if analysis is None:
            return None

        price_min, price_max = daily_fig.axes[0].get_ylim()
        fig, daily_fig = daily_fig, None   # render closes the figure
        return render_insight_image(
            fig, analysis, ticker=ticker, company_name=company_name,
            price_min=price_min, price_max=price_max,
            currency_symbol="\\$" if is_us else "₩", price_decimals=decimals,
            trades=_map_trades_to_x(trade_events, ohlc_df) if trade_events else [],
            ohlc_df=ohlc_df, facts=facts,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("[INSIGHT_IMAGE] build failed for %s: %s", ticker, exc)
        return None
    finally:
        if daily_fig is not None:
            try:
                import matplotlib.pyplot as plt

                plt.close(daily_fig)
            except Exception:  # noqa: BLE001
                pass
