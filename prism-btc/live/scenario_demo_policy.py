"""Shared DEMO MAIN policy arguments for live and native replay."""

from core.scenario_opposed_entry import configured_room_ratio
from live.scenario_profit_protection import settings

CALCULATED_REVIEW_MODE = "economic-reject-calculated-v1"
PREPARED_REACTION_ROOM_ENABLED = True
OPERATIONAL_REPLAY_PROFILE = "operational-demo-v1"
SETTING_KEYS = (
    "BTC_OPPOSED_ENTRY_ROOM_R",
    "BTC_PRE_TARGET_PROTECTION_TRIGGER_R",
    "BTC_PRE_TARGET_PROTECTION_EXIT_SLIPPAGE_BPS",
    "BTC_PRE_TARGET_FIRST_CLOSE_SLOTS",
    "BTC_HOLDING_COMPARISON_FRACTION",
    "BTC_RESIDUAL_PROTECTION_WINDOW",
    "BTC_BREAKOUT_SIZE_TRIAL",
    "BTC_DEMO_OBSERVE_LOSS_STREAK",
    "BTC_FIRST_BREAK_REVIEW",
    "BTC_REGIME_FRAMING",
    "BTC_EXTENSION_REVIEW_FRACTION",
)


def _residual_window(raw):
    # Disabled without an explicit bounded window. Never block existing protection.
    if not isinstance(raw, str) or len(raw) > 40:
        return None
    fields = raw.split(":")
    if len(fields) != 2 or not all(x.isascii() and x.isdigit() for x in fields):
        return None
    start, end = map(int, fields)
    return (start, end) if 0 < start < end else None


def _size_trial(raw):
    from decimal import Decimal, InvalidOperation
    if not isinstance(raw, str) or len(raw) > 40:
        return None
    try:
        start, end, fraction, friction = raw.split(":")
        window = _residual_window(start + ":" + end)
        if (window and all(n.isascii() and n.replace(".", "", 1).isdigit()
                           and 0 < Decimal(n) < 1 for n in (fraction, friction))):
            return (*window, fraction, friction)
    except (ValueError, InvalidOperation):
        pass
    return None


def _first_break(raw):
    if isinstance(raw, str) and len(raw) <= 40:
        slots, _, fraction = raw.partition(':')
        if (slots in ('1', '2') and fraction.isascii() and fraction.replace('.', '', 1).isdigit()
                and 0 < float(fraction) < 1):
            return int(slots), float(fraction)
    return None


def decision_protection_options(environment):
    raw = environment.get("BTC_PRE_TARGET_FIRST_CLOSE_SLOTS") or "0"
    if raw not in {str(n) for n in range(7)}:
        raise ValueError("invalid_pre_target_first_close_slots")
    # Invalid optional advice must not prevent the normal protection cycle.
    def optional_fraction(key):
        try:
            fraction = float(environment.get(key) or 0)
        except (TypeError, ValueError, OverflowError):
            return None
        return fraction if 0 < fraction < 1 else None

    return dict(
        holding_comparison_fraction=optional_fraction("BTC_HOLDING_COMPARISON_FRACTION"),
        extension_fraction=optional_fraction("BTC_EXTENSION_REVIEW_FRACTION"),
        first_close_slots=int(raw),
        regime_framing=environment.get("BTC_REGIME_FRAMING") == "true",
        first_break=_first_break(environment.get("BTC_FIRST_BREAK_REVIEW")),
        observe_loss_streak=environment.get("BTC_DEMO_OBSERVE_LOSS_STREAK") == "true",
        size_trial=_size_trial(environment.get("BTC_BREAKOUT_SIZE_TRIAL")),
        residual_window=_residual_window(environment.get("BTC_RESIDUAL_PROTECTION_WINDOW")),
        opposed_entry_room_ratio=configured_room_ratio(environment.get(SETTING_KEYS[0])),
        pre_target_protection=settings(environment),
    )


def runtime_flags(*, calculated_review, entry_contract_enabled, convergence_entry_enabled):
    return dict(
        recovery_enabled=True,
        automatic_normalization_enabled=True,
        entry_contract_enabled=entry_contract_enabled,
        entry_goal_enabled=entry_contract_enabled and calculated_review,
        pending_renewal_enabled=entry_contract_enabled and calculated_review,
        convergence_entry_enabled=convergence_entry_enabled,
        approved_rearm_enabled=calculated_review and entry_contract_enabled and convergence_entry_enabled,
    )


def broker_flags(*, calculated_review, demo_fee_reference, prepared_entry_plans):
    return dict(
        convergence_entry_enabled=True,
        entry_economics_enabled=calculated_review,
        entry_fee_reference_enabled=demo_fee_reference,
        **({"prepared_entry_plans_enabled": True} if prepared_entry_plans else {}),
    )


def validate_replay_settings(values):
    """Require explicit settings, including null for an observed disabled setting."""
    if (not isinstance(values, dict) or set(values) != set(SETTING_KEYS)
            or any(value is not None and (type(value) is not str or len(value) > 40)
                   for value in values.values())):
        raise ValueError("explicit_demo_replay_settings_required")
    decision_protection_options(values)
    return dict(values)
