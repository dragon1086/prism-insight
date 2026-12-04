"""An opt-in check for a fresh ordinary entry against confirmed price movement."""
from decimal import Decimal, InvalidOperation


def configured_room_ratio(value):
    if value in (None, ""):
        return None
    try:
        ratio = Decimal(value)
    except InvalidOperation:
        raise ValueError("invalid_opposed_entry_room_ratio") from None
    if not ratio.is_finite() or ratio <= 0:
        raise ValueError("invalid_opposed_entry_room_ratio")
    return ratio


def _confirmed(snapshot, frame, duration, count):
    latest = snapshot["as_of_ms"] // duration * duration
    points = snapshot["timeframes"][frame]["ma_path"]["confirmed_points"][-count:]
    if (len(points) != count or any(p["is_confirmed"] is not True for p in points)
            or [p["close_time_ms"] for p in points] != list(range(latest-(count-1)*duration, latest+duration, duration))):
        raise ValueError("invalid_confirmed_points")
    return points


def should_wait(snapshot, plan, context, room_ratio):
    if (room_ratio is None or plan["action"] != "OPEN" or context.get("scenario_id") is not None
            or context.get("positions") != [] or context.get("pending_entries") != []
            or len(plan.get("entries", [])) != 1 or plan["entries"][0].get("trigger_price") is not None):
        return False
    def price(value):
        amount = Decimal(str(value))
        if not amount.is_finite() or amount <= 0:
            raise ValueError("invalid_price")
        return amount

    try:
        sign = {"LONG": 1, "SHORT": -1}[plan["side"]]
        entry = price(plan["entries"][0]["price"])
        distance = sign * (entry-price(plan["hard_stop"]))
        if distance <= 0 or snapshot.get("valid") is not True:
            return False
        hourly = [price(bar["close"]) for bar in _confirmed(snapshot, "1h", 3600000, 3)]
        half_hour = _confirmed(snapshot, "30m", 1800000, 3)
        if (any(sign*(later-earlier) >= 0 for earlier,later in zip(hourly, hourly[1:]))
                or sign*(price(half_hour[-1]["close"])-price(half_hour[-2]["close"])) >= 0):
            return False
        edge = "high" if sign == 1 else "low"
        available = [sign*(price(bar[edge])-entry) for bar in half_hour]
        room = min((value for value in available if value > 0), default=None)
        return room is not None and room < distance * room_ratio
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return False
