"""KR account capacity: money slots and the count base, one switch (default = 10 slots, 10 names).

``KR_ACCOUNT_SLOTS="15:20"`` = the account's money is split into 15 slots (one slot = operating amount / 15)
and the count limits use a base of 20 names. Unset, empty or malformed = 10:10, which is today's behaviour
value for value. The US account never reads this. Everything derived from the two numbers lives here so
the research engine's account stage (full-ops, SLOTS197 / CNT197) and production use the same formulas.

The configured unit amount keeps its meaning (operating amount / 10); ``unit_amount`` rescales it to one
money slot. A holding bought under another slot count is weighed in today's slots by ``row_scale``, read
from the ``_account_slots`` stamp new rows get while the switch is on (no stamp = a 10-slot row).
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, NamedTuple

logger = logging.getLogger(__name__)

SWITCH = "KR_ACCOUNT_SLOTS"
BASE = 10                     # slot count the configured unit amount and the AI's 6~10 answer refer to
STAMP = "_account_slots"      # scenario key of a row bought while the switch is on


class Slots(NamedTuple):
    money: int   # money slots: invested weight never passes this
    count: int   # base of the count limits (rows outside a bull regime, names, sector)

    @property
    def row_cap(self) -> int:
        """Row limit while the bull money-slot mode counts weight instead of rows (16 at base 10)."""
        return self.count * 16 // 10

    @property
    def new_row_room(self) -> float:
        """Money slots a new row needs free in the bull money-slot mode (one count slot)."""
        return self.money / self.count

    @property
    def pyramid_reserve(self) -> tuple[float, float]:
        """(free room kept for new names, distinct-ticker count below which it applies)."""
        return 0.2 * self.money, 0.8 * self.count

    @property
    def sector(self) -> tuple[int, int]:
        """(names per sector, holdings from which the 30 % share check applies)."""
        return 3 * self.count // 10, 4 * self.count // 10


DEFAULT = Slots(BASE, BASE)


def kr_slots() -> Slots:
    """Slots of the KR account from the switch; anything but two positive integers ``money:count`` is the default."""
    raw = os.getenv(SWITCH, "").strip()
    if not raw:
        return DEFAULT
    try:
        money, count = (int(part) for part in raw.split(":"))
        if money < 1 or count < money:
            raise ValueError(raw)
    except ValueError:
        logger.warning("%s=%r is not 'money:count' (count >= money >= 1); using %d:%d", SWITCH, raw, *DEFAULT)
        return DEFAULT
    return Slots(money, count)


def unit_amount(configured: Any) -> Any:
    """One money slot in KRW from the configured unit amount (operating amount / 10). Default: unchanged."""
    money = kr_slots().money
    if configured is None or money == BASE:
        return configured
    return configured * BASE / money


def ai_cap(answer: Any, money: int) -> Any:
    """The AI's max_portfolio_size (asked on the 10-slot scale) in the account's money slots."""
    return answer if money == BASE else answer * money / BASE


def stamp(scenario: dict, money: int) -> None:
    """Mark a new row with the slot count it was sized under (nothing is written at the base count)."""
    if money != BASE:
        scenario[STAMP] = money


def row_scale(scenario: Any, money: Any) -> float:
    """Factor from a row's own slot size to today's: 1.5 for a 10-slot row in a 15-slot account."""
    if isinstance(scenario, (str, bytes)):
        try:
            scenario = json.loads(scenario or "{}")
        except (ValueError, TypeError):
            scenario = None
    bought = scenario.get(STAMP) if isinstance(scenario, dict) else None
    if isinstance(bought, bool) or not isinstance(bought, (int, float)) or bought <= 0:
        bought = BASE
    return 1.0 if bought == money else float(money) / bought
