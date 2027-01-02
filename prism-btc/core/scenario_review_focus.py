"""Advisory emphasis from closed primary candles. Never an execution permission."""
from math import isfinite

from core.scenario_opposed_entry import _confirmed


def _value(point, key):
    value = point[key]
    if type(value) not in (int, float) or not isfinite(value) or value <= 0:
        raise ValueError("invalid_market_reference")
    return value


def market_focus(snapshot):
    """Identify evidence to discuss, not an entry direction or trade signal."""
    if snapshot.get('valid') is not True:
        return 'UNKNOWN'
    try:
        previous, hour = _confirmed(snapshot, '1h', 3600000, 2)
        first, last = _confirmed(snapshot, '30m', 1800000, 2)
        close = _value(hour, 'close')
        change = close - _value(previous, 'close')
        progress = _value(last, 'close') - _value(first, 'close')
        fast, slow = _value(hour, 'ma10'), _value(hour, 'ma35')
        if min(fast, slow) <= close <= max(fast, slow):
            return 'CORRIDOR'
        if change * progress <= 0 or change * (fast - slow) <= 0:
            return 'MIXED'
        edge = _value(previous, 'high' if change > 0 else 'low')
        return 'BREAKOUT_CHECK' if change * (close - edge) > 0 else 'CONTINUATION_CHECK'
    except (KeyError, ValueError, TypeError, IndexError, OverflowError):
        return 'UNKNOWN'
