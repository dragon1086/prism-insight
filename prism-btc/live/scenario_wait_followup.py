"""Confirmed-bar changes since the last discretionary flat WAIT."""

import math

from live.scenario_analysis_frames import PRIMARY_FRAMES

BAR_MS = {"1h": 3_600_000, "30m": 1_800_000}


def flat_review_allowed(context):
    recovery = context.get("recovery") or {}
    return (context.get("scenario_id") is None and context.get("positions") == []
            and context.get("pending_entries") == [] and context.get("protection_ok") is True
            and context.get("new_risk_blocked") is False
            and (context.get("entry_convergence") or {}).get("status") == "ALLOWED"
            and (not recovery or (recovery.get("first_observation") is False
                                  and recovery.get("eligible") is True)))


def confirmed_changes(snapshot, context):
    wait_at = context.get("discretionary_wait_at_ms")
    as_of = snapshot.get("as_of_ms")
    if (not flat_review_allowed(context) or snapshot.get("valid") is not True
            or type(wait_at) is not int or type(as_of) is not int
            or not 0 < as_of - wait_at <= BAR_MS["30m"]):
        return None
    result = {}
    try:
        for frame in PRIMARY_FRAMES:
            width = BAR_MS[frame]
            prior_close, latest_close = (when // width * width for when in (wait_at, as_of))
            points = snapshot["timeframes"][frame]["ma_path"]["confirmed_points"]
            indexed = {p["close_time_ms"]: p for p in points if p["is_confirmed"] is True}
            if len(indexed) != sum(p["is_confirmed"] is True for p in points):
                return None
            before, after = (indexed[when] for when in (prior_close, latest_close))
            fields = ("close", "ma10", "ma35")
            if not all(type(p[k]) in (int, float) and math.isfinite(p[k]) and p[k] > 0
                       for p in (before, after) for k in fields):
                return None
            result[frame] = dict(before_close_ms=prior_close, latest_close_ms=latest_close,
                close_change=round(after["close"]-before["close"], 8),
                ma10_minus_ma35_before=round(before["ma10"]-before["ma35"], 8),
                ma10_minus_ma35_latest=round(after["ma10"]-after["ma35"], 8),
                price_position=after.get("price_position"))
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if result["30m"]["before_close_ms"] == result["30m"]["latest_close_ms"]:
        return None
    return dict(wait_as_of_ms=wait_at, frame_priority=list(PRIMARY_FRAMES), confirmed=result,
                meaning="Compare these changes with the matching recent WAIT rationale. "
                        "Judge whether the reason to wait still holds. Keep WAIT available.")
