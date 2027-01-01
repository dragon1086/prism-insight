"""As-of market descriptions for the decision ledger and offline attribution.

These labels are computed outside the model payload and never authorize an order.
"""
from engine.scenario_ma_context import _point
from engine.scenario_snapshot import TIMEFRAME_MS, candle_start


def _pair(snapshot, name):
    at = snapshot["as_of_ms"]
    width = TIMEFRAME_MS[name]
    data = snapshot["timeframes"][name]
    path = data["ma_path"]
    if (data.get("status") != "ok" or path.get("status") != "available"
            or path.get("duration_ms") != width or path.get("as_of_ms") != at):
        return None
    points = path["confirmed_points"]
    if not isinstance(points, list) or len(points) < 2:
        return None
    end = candle_start(at, width)
    before, current = points[-2:]
    for bar, close in ((before, end - width), (current, end)):
        if (bar.get("is_confirmed") is not True or bar.get("close_time_ms") != close
                or bar.get("open_time_ms") != close - width or not _point(bar, width, at, True)):
            return None
    return before, current


def _alignment(bar):
    if bar["close"] > bar["ma10"] > bar["ma35"]:
        return 1
    if bar["close"] < bar["ma10"] < bar["ma35"]:
        return -1
    return 0


def _phase(hour, half):
    previous, current = hour
    prior_half, confirmation = half
    direction = _alignment(current)
    prior = _alignment(previous)
    if direction and _alignment(confirmation) == direction:
        extreme = "high" if direction > 0 else "low"
        if (direction * (current["close"] - previous[extreme]) > 0
                and direction * (confirmation["close"] - prior_half[extreme]) > 0):
            return "BREAKOUT", direction
        if direction * (current["close"] - previous["close"]) > 0:
            return "TREND", direction
    if prior and prior * (current["close"] - previous["close"]) < 0 and (
            prior * (confirmation["close"] - prior_half["close"]) < 0):
        return "WEAKENING", prior
    if not direction and not _alignment(confirmation) and all(
            a["low"] <= b["close"] <= a["high"] for a, b in (hour, half)):
        return "RANGE", 0
    return "MIXED", 0


def entry_profile(snapshot, context):
    """Classify only a verified empty position/order inventory, independent of outcomes."""
    missing = dict(entry_phase="UNKNOWN", entry_direction="UNKNOWN")
    try:
        if (context.get("positions") or context.get("pending_entries")
                or context.get("scenario_id") is not None):
            return dict(entry_phase="NOT_ENTRY", entry_direction="NONE")
        if (context.get("positions") != [] or context.get("pending_entries") != []
                or snapshot.get("valid") is not True or type(snapshot.get("as_of_ms")) is not int):
            return missing
        hour = _pair(snapshot, "1h")
        half = _pair(snapshot, "30m")
        if not hour or not half:
            return missing
        if any(a["close_time_ms"] == b["close_time_ms"] and a["close"] != b["close"]
               for a in hour for b in half):
            return missing
        phase, direction = _phase(hour, half)
        return dict(entry_phase=phase, entry_direction={1: "UP", -1: "DOWN", 0: "NONE"}[direction])
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
        return missing
