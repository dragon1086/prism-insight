"""Slot weight of one strategy-ledger trade (KR/US shared).

Cumulative simulator returns sum per-trade ``profit_rate`` over a 10-slot book.
A rebound pilot buys only ``position_fraction`` (0.5) of a slot and an owned
adaptive campaign deploys its confirmed strategy allocation (0.30-1.0), so
their returns must count by that fraction instead of as a full slot.
Unknown or malformed metadata keeps the legacy full-slot weight. A leader first buy
(prism_core.leader_first_buy) bought ``extra_allocation`` on top of its micro-split allocation, and so
did a late add (prism_core.rail_add) on a leg of its own, so such a row can weigh more than one slot. A part sold while the row stays open
(prism_core.partial_sale, the block's ``sold`` list) no longer occupies the slot; once the row is closed
(``sold_in_profit_rate``) the trade weighs everything it bought again, with the sold parts in its profit_rate.
"""
from __future__ import annotations

import json
import math
from collections.abc import Iterable
from typing import Any


def _fraction(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or not 0 < number <= 1:
        return None
    return number


def _leader_extra(block: dict) -> float:
    """Slot weight bought on top of the allocation, over all legs (unknown or malformed counts as none)."""
    try:
        extra = sum(float(leg.get("extra_allocation") or 0) for leg in block["legs"])
    except (KeyError, AttributeError, TypeError, ValueError):
        return 0.0
    return extra if math.isfinite(extra) and extra > 0 else 0.0


def _sold(block: dict) -> float:
    try:
        return sum(float(sale["allocation"]) for sale in block.get("sold") or [])
    except (KeyError, TypeError, ValueError):
        return 0.0


def slot_fraction(scenario: Any) -> float:
    """Return the fraction of one slot a trade actually occupied (default 1.0)."""
    if isinstance(scenario, (str, bytes)):
        try:
            scenario = json.loads(scenario or "{}")
        except (ValueError, TypeError):
            return 1.0
    if not isinstance(scenario, dict):
        return 1.0
    live = scenario.get("micro_split")
    if isinstance(live, dict) and live.get("contract") == "micro-split-live-v1":
        allocation = _fraction(live.get("allocation"))
        if allocation is not None:
            return allocation + _leader_extra(live) - (0.0 if live.get("sold_in_profit_rate") else _sold(live))
    owned = scenario.get("_oneil_execution")
    if isinstance(owned, dict):
        allocation = _fraction(owned.get("strategy_allocation"))
        if allocation is not None:
            return allocation
    policy = scenario.get("regime_entry_policy")
    if isinstance(policy, dict):
        fraction = _fraction(policy.get("position_fraction"))
        if fraction is not None:
            return fraction
    return 1.0


def weighted_profit_rate(profit_rate: Any, scenario: Any) -> float:
    """Per-trade return expressed in full-slot units."""
    try:
        rate = float(profit_rate or 0)
    except (TypeError, ValueError):
        return 0.0
    return rate * slot_fraction(scenario)


def account_profit_rate(profit_rate: Any, scenario: Any) -> float:
    """``weighted_profit_rate`` in 10-slot account units for cumulative returns: a row bought while the account ran
    15 money slots (``_account_slots`` stamp) is 1/15 of the account, so it counts 10/15 of a slot."""
    from prism_core.account_slots import BASE, row_scale
    return weighted_profit_rate(profit_rate, scenario) * row_scale(scenario, BASE)


def weighted_profit_sum(rows: Iterable[tuple[Any, Any]]) -> float:
    """Sum ``(profit_rate, scenario)`` pairs in 10-slot account units (portfolio message cumulative return)."""
    return sum(account_profit_rate(rate, scenario) for rate, scenario in rows)
