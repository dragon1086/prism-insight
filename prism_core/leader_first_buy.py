"""Leader first buy: a regular first buy of a top KOSPI market-cap name starts at FACTOR x its first size.

User decision 2026-12-07 (LIVE; raises the single-name cost cap from one slot to MAX_SLOTS; the research record
is kept privately). Pure rules, no I/O: the KR agent reads the KIS master's previous-session caps and hands the
rank to prism_core.micro_split_live.prepare_entry. Only KR has a rank source, so other markets never apply it.

Scope: the regular first buy only (not an add, a pyramid row or a re-entry). Only the first leg grows: the extra
is recorded next to the plan allocation (``legs[0].extra_allocation``), so the add plan keeps its usual steps and
the row's cost can reach one slot plus the extra, at most MAX_SLOTS. Unknown rank = not applied, recorded as None.
Rollback: empty LEADER_FIRST_BUY_MARKETS.
"""
import math
import os
from decimal import ROUND_DOWN, Decimal

SWITCH, DEFAULT_MARKETS = "LEADER_FIRST_BUY_MARKETS", "KR"
TOP_N = 2             # default of LEADER_FIRST_BUY_TOP_N
FACTOR = 2.0          # default of LEADER_FIRST_BUY_FACTOR
MAX_SLOTS = 2.0       # default of LEADER_FIRST_BUY_MAX_SLOTS: cost cap of the row (one plan slot + the extra)
RANK_MARKET = "KOSPI"  # KOSDAQ names are never ranked
REASON = "LEADER_FIRST_BUY"


def markets():
    return {m.strip().upper() for m in os.getenv(SWITCH, DEFAULT_MARKETS).split(",") if m.strip()}


def _env_number(name, default, cast):
    try:
        value = cast(os.environ[name])
    except (KeyError, ValueError):
        return default
    return value if math.isfinite(value) and value > 0 else default


def top_n():
    return _env_number("LEADER_FIRST_BUY_TOP_N", TOP_N, int)


def factor():
    return _env_number("LEADER_FIRST_BUY_FACTOR", FACTOR, float)


def max_slots():
    return _env_number("LEADER_FIRST_BUY_MAX_SLOTS", MAX_SLOTS, float)


def leader_rank(ticker, caps, listing_markets, n=TOP_N):
    """(leader, rank) of ``ticker`` among KOSPI names by previous-session market cap (rank 1 = largest).

    ``caps`` maps code -> cap and ``listing_markets`` code -> "KOSPI"/"KOSDAQ" (KIS master, which already leaves
    out ETFs and ETNs). leader is True inside the top ``n``, False outside it or for a non-KOSPI name, and None
    when unknown: no master, the ticker or its cap missing, or a tie that straddles the top-``n`` boundary.
    shortcut: another KOSPI name with a missing cap is left out of the ranking, so a missing top name would
    promote the next one; fail to unknown instead if the master ever drops a large name's cap.
    """
    try:
        ticker = str(ticker)
        market = listing_markets.get(ticker)
        if market is None:
            return None, None
        if market != RANK_MARKET:
            return False, None
        ranked = [float(cap) for code, cap in caps.items() if listing_markets.get(code) == RANK_MARKET]
        ranked = [cap for cap in ranked if math.isfinite(cap) and cap > 0]
        own = float(caps[ticker])
    except Exception:  # noqa: BLE001 - an unreadable master is unknown, never a guess
        return None, None
    if not math.isfinite(own) or own <= 0:
        return None, None
    above, tied = sum(cap > own for cap in ranked), sum(cap == own for cap in ranked)
    leader = True if above + tied <= n else False if above >= n else None
    return leader, above + 1


def first_buy_size(base, market, leader, rank):
    """Ledger record of one regular first buy, or None when the switch is off for the market.

    {"applied": True/False/None, "rank", "reason"}; when applied also "base" (the first size after every other
    adjustment, so a half-size entry x 2 is back at the usual size), "extra" (bought on top of it), "sized",
    "factor" and "max_slots". The extra is clipped so that one plan slot plus the extra stays within MAX_SLOTS.
    """
    if str(market).upper() not in markets():
        return None
    record = {"applied": leader, "rank": rank, "reason": REASON}
    if leader is not True:
        return record
    base, cap = Decimal(str(base)), Decimal(str(max_slots()))
    extra = min(base * (Decimal(str(factor())) - 1), cap - 1).quantize(Decimal("0.0001"), rounding=ROUND_DOWN)
    if extra <= 0:  # a factor or cap of 1 or less configures the rule off
        return dict(record, applied=False)
    return dict(record, base=str(base), extra=str(extra), sized=str(base + extra), factor=str(factor()),
                max_slots=str(max_slots()))
