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

Late add (LATE_*, off unless MICRO_SPLIT_LATE_ADD_MARKETS names the market): one more add per row, far
above the rail. The row triggers once when close(D) >= first fill x (1 + LATE_GAIN) and the label of
session D-1 is in LATE_BULL_PREVIOUS (a close above the level on a non-bull session keeps waiting), and
the leg is bought in the close phase of the next session: min(LATE_STEP, room to LATE_ROW_MAX slots, free
slots of the account), dropped below MIN_STEP. The leg has its own stop: from the session after its fill,
a close at or below its fill x (1 - LATE_STOP) sells that leg alone in the next session's close phase;
otherwise it leaves with the row. While the leg is held it counts as part of the row's size: the rail and the
AI add plans fill the row to one slot together with it (``slot_ceiling``). The leg sits on top of the slot: it is recorded with plan allocation 0 and
``extra_allocation`` (prism_core.micro_split_live.leg_weight), so the row's allocation stays what the AI
add plans and the rail size against. Its stop is a partial sale (prism_core.partial_sale) of the leg's
share of the row's shares.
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

LATE = "LATE_ADD"
LATE_SWITCH, LATE_DEFAULT_MARKETS = "MICRO_SPLIT_LATE_ADD_MARKETS", ""
LATE_GAIN = Decimal("0.20")
LATE_STEP = Decimal("0.30")
LATE_ROW_MAX = Decimal("1.5")
LATE_STOP = Decimal("0.05")
LATE_BULL_PREVIOUS = frozenset({"strong_bull", "parabolic", "moderate_bull"})
LATE_STOP_REASON = "LATE_ADD_STOP"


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
    allocation, above = Decimal(str(block["allocation"])), late_above(block)
    rails = [leg for leg in block["legs"] if leg.get("rail") == RAIL]
    previous = Decimal(str(rails[-1]["allocation"])) if rails else allocation + above
    step = min(MAX_STEP, previous, SLOT - allocation - above)  # a held late leg is part of the row's size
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


def late_enabled(market):
    listed = os.getenv(LATE_SWITCH, LATE_DEFAULT_MARKETS).split(",")
    return str(market).upper() in {m.strip().upper() for m in listed if m.strip()}


def late_level(first_price):
    """Close needed for the row's one late-add trigger."""
    return Decimal(str(first_price)) * (1 + LATE_GAIN)


def late_step(row_slots, free_slots):
    """Slots the late add buys (``row_slots`` = everything the row bought so far), or None below MIN_STEP."""
    step = min(LATE_STEP, LATE_ROW_MAX - Decimal(str(row_slots)), Decimal(str(free_slots)))
    return step if step >= MIN_STEP else None


def late_stopped(close, leg_price):
    """The late leg's own stop, judged on closes after its fill session."""
    return Decimal(str(close)) <= Decimal(str(leg_price)) * (1 - LATE_STOP)



def late_key(trigger_session):
    """Leg ``bar_end`` (idempotency key) of the row's late add triggered in ``trigger_session``."""
    return f"late-add:{trigger_session}"


def late_leg(block):
    """The row's late-add leg, or None."""
    return next((leg for leg in block["legs"] if leg.get("rail") == LATE), None)


def late_leg_sold(block):
    """Whether the late leg's own stop already sold it."""
    return any(sale.get("reason") == LATE_STOP_REASON for sale in block.get("sold") or [])


def late_above(block):
    """Slot weight of the row's late leg while it is held (0 without one, or once its stop sold it)."""
    leg = late_leg(block)
    return Decimal(str(leg["extra_allocation"])) if leg is not None and not late_leg_sold(block) else Decimal(0)


def slot_ceiling(block):
    """Highest allocation the in-slot adds may reach: one slot together with a held late leg, on the 5%p grid."""
    from prism_core.add_plan import GRID
    return ((SLOT - late_above(block)) / GRID).to_integral_value(rounding=ROUND_DOWN) * GRID


def late_leg_fraction(block):
    """Share of the row's shares the late leg's stop sells, or None without a late leg left to sell.

    The leg's shares over all the row bought, taken from what the row holds now (prism_core.partial_sale):
    exactly the leg's shares, or its remaining part when the weight cap trimmed the row since.
    """
    from prism_core.loop_row_split import leg_quantity
    from prism_core.partial_sale import MAX_FRACTION

    leg = late_leg(block)
    if leg is None or late_leg_sold(block):
        return None
    shares, bought = leg_quantity(block, leg), sum(leg_quantity(block, each) for each in block["legs"])
    if shares <= 0:  # the leg's order bought nothing: no shares to sell
        return None
    # + 0.01 share: rounded down, the sale is the leg's whole shares whatever the division rounds to
    return min((Decimal(shares) + Decimal("0.01")) / Decimal(bought), MAX_FRACTION)
