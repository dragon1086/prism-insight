"""Bull add rail (US, user decision 2026-12-03): a deterministic add next to the AI add plans. Pure, no I/O.

Per held row (a regular first entry or a re-entry; never a pyramid row, which is itself an add),
``k`` counts the row's rail triggers. In the close phase of session D (that price counts as D's
close) the row triggers when close(D) >= first fill x (1 + FIRST_GAIN + STEP_GAIN x k) and the
US K8b label of session D-1 is bull; an unknown label never triggers. At most one trigger per row
and session, none on the entry session and none while a step is pending. The step is bought in the
close phase of the next session, without re-checking the regime: min(MAX_STEP, the previous rail
step or else the row allocation, room to one slot), target floored to the 5%p grid like the AI
acceleration continuation, dropped below MIN_STEP or when the row is gone. The AI add plans keep
no regime ban (add_plan.py); this rail is a separate add with its own bull trigger.
"""
from __future__ import annotations

import os
from datetime import timedelta
from decimal import ROUND_DOWN, Decimal

RAIL = "RAIL_ADD"
SWITCH, DEFAULT_MARKETS = "MICRO_SPLIT_RAIL_ADD_MARKETS", "US"
FIRST_GAIN = Decimal("0.05")
STEP_GAIN = Decimal("0.05")
MAX_STEP = Decimal("0.25")
SLOT = Decimal(1)
MIN_STEP = Decimal("0.01")
BULL_PREVIOUS = frozenset({"strong_bull", "moderate_bull"})  # US K8b label of the session before the trigger


def markets():
    return {m.strip().upper() for m in os.getenv(SWITCH, DEFAULT_MARKETS).split(",") if m.strip()}


def enabled(market):
    return str(market).upper() in markets()


def eligible(block):
    """A micro-split row that is not a pyramid row."""
    return block is not None and not block.get("pyramid_row")


def level(first_price, k):
    """Close needed for the (k+1)-th trigger of a row."""
    return Decimal(str(first_price)) * (1 + FIRST_GAIN + STEP_GAIN * k)


def key(trigger_session, step):
    """Leg ``bar_end`` (idempotency key) of the ``step``-th rail add (1-based) triggered in ``trigger_session``."""
    return f"rail-add:{trigger_session}:{step}"


def target(block):
    """Allocation after the next rail step, or None when the step is below MIN_STEP."""
    from prism_core.add_plan import GRID
    allocation = Decimal(str(block["allocation"]))
    rails = [leg for leg in block["legs"] if leg.get("rail") == RAIL]
    previous = Decimal(str(rails[-1]["allocation"])) if rails else allocation
    step = min(MAX_STEP, previous, SLOT - allocation)
    goal = ((allocation + step) / GRID).to_integral_value(rounding=ROUND_DOWN) * GRID
    return goal if goal - allocation >= MIN_STEP else None


def previous_session(market, day):
    """The trading session before ``day`` (exchange calendar, weekday fallback)."""
    from prism_core.add_plan import is_session
    day -= timedelta(days=1)
    for _ in range(15):
        if is_session(market, day):
            return day
        day -= timedelta(days=1)
    return day
