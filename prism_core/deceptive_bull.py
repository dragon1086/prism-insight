"""Is the previous completed session a bull label that is narrow (KR) or already extended (US)?

Pure functions for two regular-first-buy pauses (user-approved LIVE 2026-12-06):
- KR narrow bull: bull label and market breadth (prism_core.market_breadth) below the limit;
- US extended bull: bull label and the S&P 500 far above its 200-session average (since 2026-12-12; before that,
  and with BUY_GATE_EXTENDED_BULL_MEASURE=return120, its price return over the last 120 sessions above the limit).
The label is the production regime of that session, from the same builders as
prism_core.sideways_from_bull. ``None`` means unknown: the buy gate records it and does not block.

Also the index state of the US long-bear first buy (user-approved LIVE 2026-12-07; the research record is
kept privately): the S&P 500 price index closed below its 200-session average and that average is lower
than 20 sessions earlier. No regime label is read. prism_core.micro_split_live.long_bear_first_size sizes
the regular first buy at the factor; unknown never resizes. Rollback: empty LONG_BEAR_FIRST_BUY_HALF_MARKETS.

And the US bear-rally first-buy pause (user-approved LIVE 2026-12-09; the research record is kept privately):
the previous session is a bull label while the same 200-session average is lower than 20 sessions earlier,
i.e. a rally inside a falling long-term trend. cores.buy_gate refuses the regular first buy (BUY_GATE_BEAR_RALLY_MARKETS).

And the US sustained-bear pause (user-approved LIVE 2026-12-12): the long-bear state above has held for 40
sessions in a row and the index closed at a 252-session low within the last 40 sessions. cores.buy_gate refuses
regular first buys and re-entry buys (BUY_GATE_SUSTAINED_BEAR_MARKETS); adds are not touched.
"""
import os

from prism_core.sideways_from_bull import BULL

NARROW_BULL_MAX_BREADTH = 0.54     # default of BUY_GATE_NARROW_BULL_MAX_BREADTH
EXTENDED_BULL_MIN_RETURN = 0.07    # default of BUY_GATE_EXTENDED_BULL_MIN_RETURN
EXTENDED_BULL_SESSIONS = 120
EXTENDED_BULL_MIN_MA200_GAP = 0.088   # default of BUY_GATE_EXTENDED_BULL_MIN_MA200_GAP (user-approved 2026-12-12)
LONG_BEAR_SWITCH, LONG_BEAR_DEFAULT_MARKETS = "LONG_BEAR_FIRST_BUY_HALF_MARKETS", "US"
LONG_BEAR_FACTOR = 0.5             # default of LONG_BEAR_FIRST_BUY_FACTOR
LONG_BEAR_MA_SESSIONS = 200        # simple average of the S&P 500 price index closes
LONG_BEAR_SLOPE_SESSIONS = 20      # the average is compared with itself this many sessions earlier
SUSTAINED_BEAR_SESSIONS = 40       # the long-bear state has held this many sessions in a row
SUSTAINED_BEAR_LOW_SESSIONS = 252  # a closing low of this many sessions ...
SUSTAINED_BEAR_LOW_WITHIN = 40     # ... was set within this many sessions


class SessionLabels(list):
    """Regime labels of completed sessions (oldest first) with what the last session's gates also read."""
    last_session = None    # date of the last label's session
    index_closes = None    # US: S&P 500 closes up to that session, oldest first


def _env_float(name, default):
    try:
        return float(os.environ[name])
    except (KeyError, ValueError):
        return default


def narrow_bull_max_breadth():
    return _env_float("BUY_GATE_NARROW_BULL_MAX_BREADTH", NARROW_BULL_MAX_BREADTH)


def extended_bull_min_return():
    return _env_float("BUY_GATE_EXTENDED_BULL_MIN_RETURN", EXTENDED_BULL_MIN_RETURN)


def extended_bull_measure():
    """"ma200" (close over its 200-session average) unless BUY_GATE_EXTENDED_BULL_MEASURE=return120 (rollback)."""
    return "return120" if os.getenv("BUY_GATE_EXTENDED_BULL_MEASURE", "").strip().lower() == "return120" else "ma200"


def extended_bull_min_ma200_gap():
    return _env_float("BUY_GATE_EXTENDED_BULL_MIN_MA200_GAP", EXTENDED_BULL_MIN_MA200_GAP)


def index_return(closes, sessions=EXTENDED_BULL_SESSIONS):
    """Last close over the close ``sessions`` sessions earlier, minus 1; None when the history is short."""
    if closes is None or len(closes) <= sessions or not closes[-1 - sessions]:
        return None
    return closes[-1] / closes[-1 - sessions] - 1


def narrow_bull(prev_label, breadth, max_breadth=NARROW_BULL_MAX_BREADTH):
    """True/False; None when the label or the breadth is unknown."""
    if prev_label is None or breadth is None:
        return None
    return prev_label in BULL and breadth < max_breadth


def extended_bull(prev_label, closes, sessions=EXTENDED_BULL_SESSIONS, min_return=EXTENDED_BULL_MIN_RETURN):
    """True/False; None when the label or the index return is unknown."""
    gain = index_return(closes, sessions)
    if prev_label is None or gain is None:
        return None
    return prev_label in BULL and gain > min_return


def index_ma200_gap(closes, ma_sessions=200):
    """Last close over the average of the last ``ma_sessions`` closes, minus 1; None when the history is short."""
    if closes is None or len(closes) < ma_sessions:
        return None
    average = sum(closes[-ma_sessions:]) / ma_sessions
    return closes[-1] / average - 1 if average > 0 else None


def extended_bull_ma200(prev_label, closes, min_gap=EXTENDED_BULL_MIN_MA200_GAP):
    """True/False; None when the label or the average is unknown."""
    gap = index_ma200_gap(closes)
    if prev_label is None or gap is None:
        return None
    return prev_label in BULL and gap > min_gap


def long_bear_markets():
    return {m.strip().upper() for m in os.getenv(LONG_BEAR_SWITCH, LONG_BEAR_DEFAULT_MARKETS).split(",") if m.strip()}


def long_bear_factor():
    """Share of the first size that is bought; a value outside (0, 1) is not a reduction and keeps the default."""
    value = _env_float("LONG_BEAR_FIRST_BUY_FACTOR", LONG_BEAR_FACTOR)
    return value if 0 < value < 1 else LONG_BEAR_FACTOR


def long_bear_measures(closes, ma_sessions=LONG_BEAR_MA_SESSIONS, slope_sessions=LONG_BEAR_SLOPE_SESSIONS):
    """(last close / its ``ma_sessions`` average - 1, that average / the one ``slope_sessions`` earlier - 1).

    (None, None) when the history is shorter than ma_sessions + slope_sessions + 1 closes.
    """
    if closes is None or len(closes) < ma_sessions + slope_sessions + 1:
        return None, None
    average = sum(closes[-ma_sessions:]) / ma_sessions
    earlier = sum(closes[-ma_sessions - slope_sessions:-slope_sessions]) / ma_sessions
    if not (average > 0 and earlier > 0):
        return None, None
    return closes[-1] / average - 1, average / earlier - 1


def long_bear(closes, ma_sessions=LONG_BEAR_MA_SESSIONS, slope_sessions=LONG_BEAR_SLOPE_SESSIONS):
    """True when the last close is below its average and the average is falling; None when unknown."""
    gap, slope = long_bear_measures(closes, ma_sessions, slope_sessions)
    if gap is None:
        return None
    return gap < 0 and slope < 0


def bear_rally(prev_label, closes, ma_sessions=LONG_BEAR_MA_SESSIONS, slope_sessions=LONG_BEAR_SLOPE_SESSIONS):
    """True when the previous session is a bull label while the index average is lower than ``slope_sessions``
    earlier (wherever the close is); None when the label or the average is unknown."""
    _, slope = long_bear_measures(closes, ma_sessions, slope_sessions)
    if prev_label is None or slope is None:
        return None
    return prev_label in BULL and slope < 0


def sustained_bear(closes, run=SUSTAINED_BEAR_SESSIONS, low_sessions=SUSTAINED_BEAR_LOW_SESSIONS,
                   low_within=SUSTAINED_BEAR_LOW_WITHIN):
    """True when long_bear held on each of the last ``run`` sessions and one of the last ``low_within`` closes
    was the lowest of its own ``low_sessions`` closes; None when the history cannot decide it."""
    if closes is None:
        return None
    for back in range(run):
        state = long_bear(closes[:len(closes) - back])
        if state is None:
            return None
        if not state:
            return False
    if len(closes) < low_sessions + low_within - 1:
        return None
    return any(closes[end - 1] <= min(closes[end - low_sessions:end])
               for end in range(len(closes) - low_within + 1, len(closes) + 1))
