"""What the ledger recorded about one closed trade, for the retrospective (KR/US). Read-only.

Why (2026-12-29, KR 263860): the journal AI saw the stop set at the buy (70,406) and the stop that sold
(74,400) but not the review that had raised it, nor the two buys behind the average price, and stored
"which stop applied cannot be verified" as a universal lesson.
"""
from __future__ import annotations

import logging
from datetime import datetime

from prism_core.time_windows import KST

_LOG = logging.getLogger(__name__)
_LOG_SQL = {
    "KR": """SELECT adjusted_at, old_stop_loss, new_stop_loss, adjustment_reason FROM portfolio_adjustment_log
             WHERE account_key=? AND ticker=? AND adjusted_at>=? AND adjusted_at<=? ORDER BY adjusted_at, id""",
    "US": """SELECT adjusted_at, old_stop_loss, new_stop_loss, adjustment_reason FROM us_portfolio_adjustment_log
             WHERE account_key=? AND ticker=? AND adjusted_at>=? AND adjusted_at<=? ORDER BY adjusted_at, id""",
}
_STOP_SQL = {"KR": "SELECT stop_loss FROM stock_holdings WHERE id=?",
             "US": "SELECT stop_loss FROM us_stock_holdings WHERE id=?"}


def _num(value):
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _same(a, b):
    return a is not None and b is not None and abs(a - b) <= 1e-6 * max(1.0, abs(b))


def _kst(text):
    """'2026-12-28 14:59' in Korea time. The logs are naive Korea time, scenario blocks carry an offset."""
    try:
        at = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return str(text)
    return (at.astimezone(KST) if at.tzinfo else at).strftime("%Y-%m-%d %H:%M")


def _rule_changes(scenario):
    """Stop moves the holding rules write to the scenario, not to the adjustment log: (at, old, new, reason)."""
    from prism_core import core_hold, runner_hold

    runner, core = scenario.get(runner_hold.SCENARIO_KEY), scenario.get(core_hold.SCENARIO_KEY)
    if isinstance(runner, dict) and runner.get("stop_set_at"):
        yield (_kst(runner["stop_set_at"]), _num(runner.get("stop_set_from")), _num(runner.get("stop_set_to")),
               "runner rule: stop moved to the first buy price")
    if isinstance(core, dict) and core.get("proven_at"):
        yield (_kst(core["proven_at"]), None, _num(core.get("entry_first")),
               "long-hold rule: stop moved to the first buy price")


def stop_changes(cursor, *, market, holding_ids, scenario, account_key, ticker, buy_date, until=None):
    """{"initial", "changes": [{at, from, to, reason}], "final"} of one trade, or None when unreadable.

    Call it before the sale deletes the holding row and the log. The log has no row id and may still hold
    an older trade or another row of the ticker, so only changes since this buy that start from the stop
    this row had at that moment are taken. ``final`` is the row's stop at the sale (None without a row).
    """
    from prism_core.runner_hold import load_scenario

    try:
        market = str(market).upper()
        scenario = load_scenario(scenario)
        rows = cursor.execute(_LOG_SQL[market], (account_key, ticker, buy_date, until or "9999")).fetchall()
        found = [(_kst(r[0]), _num(r[1]), _num(r[2]), str(r[3] or "").strip()) for r in rows]
        found = sorted([*found, *_rule_changes(scenario)], key=lambda change: change[0])
        initial = stop = _num(scenario.get("stop_loss"))
        changes = []
        for at, old, new, reason in found:
            if new is None or _same(stop, new) or (old is not None and not _same(old, stop)):
                continue
            changes.append({"at": at, "from": stop, "to": new, "reason": reason})
            stop = new
        final = None
        if len(holding_ids) == 1:
            row = cursor.execute(_STOP_SQL[market], (holding_ids[0],)).fetchone()
            final = _num(row[0]) if row else None
        return {"initial": initial, "changes": changes, "final": final}
    except Exception as error:  # noqa: BLE001 - the retrospective never blocks a sale
        _LOG.warning("[JOURNAL][%s] %s stop history unavailable: %s", market, ticker, error)
        return None


def prompt_block(scenario, stops, *, market, buy_price):
    """The trade's buys, stop changes and peak as journal prompt text; what is not recorded says so."""
    from prism_core.add_plan import TYPE_LABELS
    from prism_core.micro_split_live import leg_weight, record

    us = str(market).upper() == "US"

    def money(value):
        return f"${value:,.2f}" if us else f"{value:,.0f} KRW"

    lines = ["## Trade Record (this trade only, strategy ledger, Korea time)"]
    block = record(scenario)
    legs = (block or {}).get("legs") or []
    if legs:
        lines.append("- Buys:")
        for leg in legs:
            kind = "first buy"
            if leg.get("kind") == "ADD":
                why = TYPE_LABELS.get(leg.get("scenario_type"), ("", ""))[1] or str(leg.get("rail") or "")
                kind = "add" + (f", {why}" if why else "")
            lines.append(f"  - {_kst(leg.get('at'))}: {money(float(leg['price']))}, "
                         f"{float(leg_weight(leg)):.0%} of one slot ({kind})")
        if len(legs) > 1:
            lines.append(f"- The Buy Price above ({money(float(buy_price))}) is the average cost of these buys; "
                         "nothing was bought at that price.")
    else:
        lines.append("- Buys: no split-buy record for this trade")
    if stops is None:
        lines.append("- Stop changes: not available for this trade (unknown, not 'none')")
    else:
        changes, final = stops["changes"], stops["final"]
        last = changes[-1]["to"] if changes else stops["initial"]
        lines.append("- Stop changes:" if changes else "- Stop changes: none recorded")
        lines += [f"  - {c['at']}: {money(c['from']) if c['from'] is not None else 'unknown'} → {money(c['to'])}. "
                  f"Reason: {' '.join(c['reason'].split()) or 'not recorded'}" for c in changes]
        if final is not None:
            lines.append(f"- Stop in force at the sale: {money(final)}")
            if not _same(final, last):
                lines.append("- When and why the stop moved to that value is not recorded here. Holding rules also "
                             "move the stop, so this is a gap in this record, not a conflict between two stops.")
    peak = _num((scenario or {}).get("highest_price"))
    lines.append(f"- Highest price since the buy, as tracked by the system: {money(peak) if peak else 'not recorded'}")
    lines.append("- The stop set at the buy is only the starting stop. A sale at a later stop listed here followed "
                 "the stop in force; do not report the difference as a mismatch.")
    return "\n".join(lines) + "\n"
