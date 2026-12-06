"""Is the previous completed session a bull label that is narrow (KR) or already extended (US)?

Pure functions for two regular-first-buy pauses (user-approved LIVE 2026-12-06):
- KR narrow bull: bull label and market breadth (prism_core.market_breadth) below the limit;
- US extended bull: bull label and the S&P 500 price return over the last 120 sessions above the limit.
The label is the production regime of that session, from the same builders as
prism_core.sideways_from_bull. ``None`` means unknown: the buy gate records it and does not block.
"""
import os

from prism_core.sideways_from_bull import BULL

NARROW_BULL_MAX_BREADTH = 0.54     # default of BUY_GATE_NARROW_BULL_MAX_BREADTH
EXTENDED_BULL_MIN_RETURN = 0.07    # default of BUY_GATE_EXTENDED_BULL_MIN_RETURN
EXTENDED_BULL_SESSIONS = 120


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
