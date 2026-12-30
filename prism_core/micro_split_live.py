"""B3 micro-split LIVE (KR/US): fractional first entry and in-slot adds on one holding row.

The holding row's ``scenario["micro_split"]`` is the single source of truth for
the strategy position: current slot allocation (0..1), the unit amount of one
slot, and every leg (allocation, price, time). A leader first buy (prism_core.leader_first_buy)
also records ``extra_allocation`` on the first leg: bought on top of the allocation, which stays
the add-plan basis, and counted by every money view (``leg_weight``, ``slot_fraction``).
The row's ``buy_price`` stays the
initial entry; trading_history records the cost-weighted entry of the legs. Strategy records stay independent of broker
fills, like the legacy full-slot entry. OFF unless MICRO_SPLIT_LIVE_ENABLED.
"""
from __future__ import annotations

import contextlib
import json
import os
from copy import deepcopy
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal

from prism_core.leader_first_buy import first_buy_size
from prism_core.slot_weight import slot_fraction

SCENARIO_KEY = "micro_split"
CONTRACT = "micro-split-live-v1"


def live_enabled(market):
    flag = os.getenv("MICRO_SPLIT_LIVE_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
    markets = {m.strip().upper() for m in os.getenv("MICRO_SPLIT_LIVE_MARKETS", "KR,US").split(",") if m.strip()}
    return flag and str(market).upper() in markets


def pyramid_rows_enabled():
    """#288 pyramid rows for micro-split holdings (user decision 2026-11-08), default off.

    On: a held micro-split winner may open another independent row (max 3) that is itself a
    micro-split position. Off: micro-split rows stay out of #288 (LEGACY_PYRAMID_BLOCKED_MICRO_SPLIT).
    """
    return os.getenv("PYRAMID_ROWS_MICRO_SPLIT_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}


PYRAMID_RESERVE_DEFAULT = 2        # free rows kept for new names (user decision 2026-11-08, after replay)
PYRAMID_RESERVE_BELOW_DEFAULT = 8  # the reserve applies only below this many distinct tickers
_ACCOUNT_TICKERS_SQL = {"KR": "SELECT ticker FROM stock_holdings WHERE account_key = ?",
                        "US": "SELECT ticker FROM us_stock_holdings WHERE account_key = ?"}


def _own_cursor(agent):
    """A separate cursor, so a read here never resets the caller's shared cursor results."""
    conn = getattr(agent, "conn", None)
    return conn.cursor() if conn is not None else agent.cursor


def _setting(name, default):
    value = int(os.getenv(name, str(default)).strip())
    if value < 0:
        raise ValueError(name)
    return value


def pyramid_reserve_check(row_tickers, max_slots, used=None, *, slots=None):
    """(ok, reason) for opening one more pyramid row, counted in holding ROWS like the MAX_SLOTS
    new-entry limit. free_after = max_slots - (rows + 1). While the account holds fewer than
    PYRAMID_RESERVE_BELOW_TICKERS (default 8) distinct tickers, free_after must stay >=
    PYRAMID_RESERVE_SLOTS (default 2); at or above it the reserve is 0. MAX_SLOTS always holds.
    Unreadable settings or holdings fail closed. New-name entries never call this.
    The weighted-slot AI cap stays a separate check in the buy path.
    ``slots`` (prism_core.account_slots.Slots, KR with KR_ACCOUNT_SLOTS on): rows count against its count
    base, weight against ``max_slots`` (its money slots), and the reserve, row cap and new-row room are its
    derived values instead of the settings. None = the settings, as before."""
    try:
        if slots is None:
            reserve = _setting("PYRAMID_RESERVE_SLOTS", PYRAMID_RESERVE_DEFAULT)
            below = _setting("PYRAMID_RESERVE_BELOW_TICKERS", PYRAMID_RESERVE_BELOW_DEFAULT)
            rows_max, cap, room = max_slots, MONEY_SLOT_ROW_CAP, 1
        else:
            (reserve, below), rows_max, cap, room = slots.pyramid_reserve, slots.count, slots.row_cap, slots.new_row_room
        tickers = list(row_tickers)
        if used is None:
            max_slots = rows_max
            free_after = int(max_slots) - (len(tickers) + 1)
        else:  # money mode: invested weight plus one full slot for the new row, rows under the row cap
            if len(tickers) + 1 > cap:
                return False, f"PYRAMID_MAX_SLOTS:rows={len(tickers)}/{cap}"
            free_after = int(max_slots) - (float(used) + room)
            if free_after < -1e-9:
                return False, f"PYRAMID_MAX_SLOTS:used={float(used):.2f}/{max_slots}"
    except (TypeError, ValueError):
        return False, "PYRAMID_RESERVE_SLOTS:UNKNOWN"
    names = len({str(t) for t in tickers})
    required = reserve if names < below else 0
    if free_after < 0:
        return False, f"PYRAMID_MAX_SLOTS:rows={len(tickers)}/{max_slots}"
    if free_after < required:
        return False, f"PYRAMID_RESERVE_SLOTS:free_after={free_after}<{required} (tickers={names}<{below})"
    return True, f"PYRAMID_RESERVE_SLOTS_OK:free_after={free_after}>={required} (tickers={names})"


def pyramid_slot_check(agent, *, market, ticker, logger=None, regime=None):
    """Reserve rule for the active account, run BEFORE sizing (no add plan for a blocked row): (ok, reason).
    In money mode (``money_slot_mode``) the same rule counts invested weight: ``used`` slots replace rows."""
    try:
        cursor, scope = _own_cursor(agent), (agent._account_scope()[0],)
        rows = cursor.execute(_ACCOUNT_TICKERS_SQL[str(market).upper()], scope).fetchall()
        slots = getattr(agent, "account_slots", None)  # KR with KR_ACCOUNT_SLOTS on, else None
        if money_slot_mode(market, regime):
            used = used_slots((r[0] for r in cursor.execute(_ACCOUNT_SCENARIOS_SQL[str(market).upper()], scope)),
                              agent.max_slots if slots else None)
            ok, reason = pyramid_reserve_check([row[0] for row in rows], agent.max_slots, used=used, slots=slots)
        else:
            ok, reason = pyramid_reserve_check([row[0] for row in rows], agent.max_slots, slots=slots)
    except Exception:  # noqa: BLE001 - unknown usage fails closed
        ok, reason = False, "PYRAMID_RESERVE_SLOTS:UNKNOWN"
    if logger:
        logger.warning("[PYRAMID_ROW][%s] %s %s: %s", market, ticker, "slot ok" if ok else "blocked", reason)
    return ok, reason


def pyramid_row_check(agent, *, market, ticker, plan, logger=None):
    """Flag-on pyramid row admission: (ok, reason). The row must be micro-split (a B3 plan was
    built) and pass the reserve rule for the active account."""
    if plan is None:
        if logger:
            logger.warning("[PYRAMID_ROW][%s] %s blocked: PYRAMID_ROW_NO_MICRO_PLAN", market, ticker)
        return False, "PYRAMID_ROW_NO_MICRO_PLAN"
    return pyramid_slot_check(agent, market=market, ticker=ticker, logger=logger)


def rows_cost_weighted_entry(rows):
    """Cost-weighted entry of a ticker's rows [(buy_price, scenario)], or None when a row is unreadable.

    A micro-split row weighs its slot allocation at its leg-weighted entry (its ``buy_price`` is
    only the first leg); a legacy row weighs one slot at ``buy_price``. Slot weights equal cost
    weights because rows of one account share that account's slot amount.
    """
    cost = units = Decimal(0)
    for buy_price, scenario in rows:
        if isinstance(scenario, str):
            scenario = json.loads(scenario or "{}")
        block = record(scenario)
        if block is not None:
            # what the row holds now (without a partial sale: allocation + leader extra at the leg-weighted entry)
            weight, entry = held(block)[0], average_entry(block)
        else:
            weight, entry = Decimal(str(slot_fraction(scenario))), _dec(buy_price)
        cost += weight
        units += weight / entry
    return float(cost / units) if units > 0 else None


def plan_adds_enabled(market):
    """Scenario-based (add_plan) LIVE adds; on with micro-split LIVE.

    ``MICRO_SPLIT_LIVE_ADDS_ENABLED=false`` is the emergency kill switch for adds
    only (the fractional first entry stays LIVE). The fixed +2%/+4% ladder never
    places LIVE orders since 2026-10-02 (docs/micro-split/ADD_SCENARIOS_DESIGN_ko.md).
    """
    flag = os.getenv("MICRO_SPLIT_LIVE_ADDS_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}
    return flag and live_enabled(market)


def _dec(value):
    number = Decimal(str(value))
    if not number.is_finite() or number <= 0:
        raise ValueError("positive finite number required")
    return number


def scaled_cash(unit_amount, allocation, market):
    """Order notional for an allocation of one slot (KRW whole won, USD cents), rounded down."""
    quantum = Decimal(1) if str(market).upper() == "KR" else Decimal("0.01")
    value = (_dec(unit_amount) * _dec(allocation)).quantize(quantum, rounding=ROUND_DOWN)
    if value <= 0:
        raise ValueError("allocation below one currency unit")
    return int(value) if quantum == 1 else float(value)


def fill_to_target_cash(unit_amount, ticker_allocation, held_quantity, price, market):
    """Order notional that brings the broker holding up to PRISM's ticker allocation, never above (0 if there).

    Why (2026-11-14, user decision): whole-share rounding leaves the broker below the strategy ledger
    (JNJ 0.8 x $1,000 bought 2 x $284.55 = $569), and an add of only the delta ($100 < one share)
    never closes that gap, so an add orders the gap to the new allocation instead.
    """
    quantum = Decimal(1) if str(market).upper() == "KR" else Decimal("0.01")
    value = (_dec(unit_amount) * _dec(ticker_allocation) - _dec(held_quantity) * _dec(price)).quantize(
        quantum, rounding=ROUND_DOWN)
    value = max(value, Decimal(0))
    return int(value) if quantum == 1 else float(value)


ADD_CATCH_UP_SWITCH = "MICRO_SPLIT_ADD_CATCH_UP_MARKETS"


def add_catch_up_enabled(market):
    """Whether an add order catches up with the money the strategy ledger put into the ticker; off by default."""
    return str(market).upper() in {m.strip().upper() for m in os.getenv(ADD_CATCH_UP_SWITCH, "").split(",") if m.strip()}


def catch_up_cash(agent, *, market, symbol, account_key, row_id, block, added, held_quantity):
    """Order notional that brings the money paid for the ticker's open rows up to what the strategy ledger put
    into them (0 when already there), or None when the money paid is unknown (the usual sizing then applies).

    ``block`` is the row's record before this add of ``added`` slots. Money paid is each leg's shares at the
    price that sized its order; it is known only while the ledger's shares are exactly the broker's. Unlike
    ``fill_to_target_cash`` the holding is counted at cost, so a risen price does not shrink the add. A part
    sold since stays on both sides, so it is never bought back.
    """
    from prism_core.loop_row_split import _ROWS_SQL, _micro_block, leg_quantity, row_ledger_quantity

    try:
        rows = _own_cursor(agent).execute(_ROWS_SQL[market], (symbol, account_key)).fetchall()
        blocks = [block] + [_micro_block(r[1]) for r in rows if int(r[0]) != int(row_id)]
        if sum(row_ledger_quantity({SCENARIO_KEY: b}) for b in blocks) != held_quantity:
            return None
        value = _dec(block["unit_amount"]) * _dec(added)
        for b in blocks:
            for leg in b["legs"]:
                value += (_dec(b["unit_amount"]) * leg_weight(leg)
                          - leg_quantity(b, leg) * _dec(leg.get("order_price") or leg["price"]))
        value = max(value, Decimal(0)).quantize(Decimal(1) if market == "KR" else Decimal("0.01"), rounding=ROUND_DOWN)
        return int(value) if market == "KR" else float(value)
    except Exception:  # noqa: BLE001 - a legacy or unreadable row: the money paid is unknown
        return None


def one_share_floor_cash(unit_amount, held_quantity, price, market):
    """Cash for exactly one share when the add budget is below one share, or 0 to keep the block.

    Why (2026-11-15, user decision): the 5%p add steps are below one share of AAPL, JNJ, BKH or a
    480,000-won KR stock at the live account size, so no add was ever executed (6/6 blocked in the
    11/02~15 review). One share is allowed when the broker holding is known and one more share keeps
    the ticker within one full slot; an unknown holding stays blocked.
    """
    if held_quantity is None:
        return 0
    cost = _dec(price) * (_dec(held_quantity) + 1)
    if cost > _dec(unit_amount):
        return 0
    return int(_dec(price).quantize(Decimal(1), rounding=ROUND_CEILING)) if str(market).upper() == "KR" else float(price)


async def broker_held_quantity(trading, symbol):
    """Shares of symbol held at the broker, or None when not authoritative.

    KR has a checked balance query (HELD/FLAT/UNKNOWN); the US trader only has the plain one, where
    0 also means a failed query, so only a positive count counts. FLAT is None too: an add never
    rebuilds a position the broker does not hold.
    """
    import asyncio

    from prism_core.execution_service import normalize_checked_holding

    try:
        checked = getattr(trading, "get_holding_quantity_checked", None)
        if callable(checked):
            state, quantity = normalize_checked_holding(await asyncio.to_thread(checked, symbol))
            return quantity if state == "HELD" else None
        plain = getattr(trading, "get_holding_quantity", None)
        if callable(plain):
            quantity = await asyncio.to_thread(plain, symbol)
            return quantity if type(quantity) is int and quantity > 0 else None
    except Exception:  # noqa: BLE001 - an unreadable balance falls back to the delta order
        return None
    return None


# Conviction tilt (2026-10-04, user-approved design 2): top setups start one step bigger.
# The B3 plan (and its plan_hash, the B3 virtual ledger) keeps the volatility-based initial;
# the tilt is stored explicitly on the holding's micro_split block, which every LIVE consumer
# reads (order cash, slots, messages, dashboard, journal, signals, add rails).
CONVICTION_TRIGGERS = {"KR": frozenset({"일중 상승률 상위주", "갭 상승 모멘텀 상위주"}),
                       "US": frozenset({"Intraday Rise Top", "Gap Up Momentum Top"})}
CONVICTION_MIN_SCORE = Decimal(8)
CONVICTION_STEP = Decimal("0.20")
CONVICTION_CAP = Decimal("0.80")
CONVICTION_REASON = "CONVICTION_TOP_SETUP"


def conviction_tilt_enabled():
    """Kill switch MICRO_SPLIT_CONVICTION_TILT (default on)."""
    return os.getenv("MICRO_SPLIT_CONVICTION_TILT", "true").strip().lower() not in {"0", "false", "no", "off"}


def conviction_trigger(market, trigger_type):
    """True when the trigger is in the market's strong set (score not checked)."""
    return str(trigger_type or "").strip() in CONVICTION_TRIGGERS.get(str(market).upper(), frozenset())


def conviction_tilt(base, *, market, buy_score, trigger_type):
    """{"base", "tilted", "reason", ...} for a top setup, else None.

    Top setup: buy_score >= 8 AND a strong trigger. Tilted = min(0.80, base + 0.20); a base
    already at the cap gets no record (nothing changes).
    """
    if not conviction_tilt_enabled() or not conviction_trigger(market, trigger_type):
        return None
    if isinstance(buy_score, bool):
        return None
    try:
        score = Decimal(str(buy_score))
    except ArithmeticError:
        return None
    if not score.is_finite() or score < CONVICTION_MIN_SCORE:
        return None
    base = _dec(base)
    tilted = min(CONVICTION_CAP, base + CONVICTION_STEP)
    if tilted <= base:
        return None
    return {"base": str(base), "tilted": str(tilted), "reason": CONVICTION_REASON,
            "buy_score": float(score), "trigger_type": str(trigger_type).strip()}


# Re-entry first size (2026-11-08, user decision after H-1106-reentry-shrink): a LIVE re-entry starts
# at REENTRY_V3_FIRST_SIZE_FACTOR x the B3 initial; adds still come from the add_plan rails.
REENTRY_SIZE_REASON = "REENTRY_FIRST_SIZE"
# H-1109 LIVE (2026-11-09, user decision): a re-entry in a bull regime keeps the full B3 initial;
# sideways, bear and MISSING regimes keep the REENTRY_V3_FIRST_SIZE_FACTOR size.
# 2026-11-10 (user decision): the switch also takes a market list ("KR") - US bull re-entries lost under
# both the current and the K8b regime, so US goes back to the factor. "true" still means KR and US.
REENTRY_BULL_SIZE_REASON = "REENTRY_BULL_FULL_SIZE"
REENTRY_MA20R_SIZE_REASON = "REENTRY_MA20R_FULL_SIZE"


def _bull_full_size_market(market):
    raw = os.getenv("REENTRY_V3_BULL_FULL_SIZE", "false").strip()
    if raw.lower() in {"1", "true", "yes", "on"}:
        return True
    return str(market).upper() in {m.strip().upper() for m in raw.split(",") if m.strip()}


def reentry_first_size(base, scenario, market=None):
    """{"base", "sized", "factor", "reason"} for a re-entry scenario when the factor is below 1, else None.

    With REENTRY_V3_BULL_FULL_SIZE on for the market, a bull-regime re-entry records factor 1 (the full B3 initial).
    """
    meta = (scenario or {}).get("reentry") if isinstance(scenario, dict) else None
    if not isinstance(meta, dict) or not meta.get("version"):
        return None
    regime = scenario.get("_deterministic_market_regime")
    if meta.get("signal") == "MA20R":
        # H-1116 (user decision 2026-11-16): the MA20 recovery re-entry takes the full B3 initial in every regime
        # (the account replay that passed used a full slot; half size halved the gain).
        base = _dec(base)
        return {"base": str(base), "sized": str(base), "factor": "1", "reason": REENTRY_MA20R_SIZE_REASON,
                "regime": regime}
    # NH52 (user decision 2026-12-07) only buys after a bull session and keeps the default re-entry factor.
    if _bull_full_size_market(market) and regime in _BULL and meta.get("signal") != "NH52":
        base = _dec(base)
        return {"base": str(base), "sized": str(base), "factor": "1", "reason": REENTRY_BULL_SIZE_REASON,
                "regime": regime}
    try:
        factor = Decimal(os.getenv("REENTRY_V3_FIRST_SIZE_FACTOR", "1").strip())
    except ArithmeticError:
        return None
    if not factor.is_finite() or not 0 < factor < 1:
        return None
    base = _dec(base)
    sized = (base * factor).quantize(Decimal("0.0001"), rounding=ROUND_DOWN)
    return {"base": str(base), "sized": str(_dec(sized)), "factor": str(factor), "reason": REENTRY_SIZE_REASON}


# Extended breakout first size (user decision 2026-12-03): in a bull regime the BUY prompt's 2a target no longer
# needs the chase limit, so a regular first entry on that target above the limit starts at half the B3 initial.
EXTENDED_BREAKOUT_REASON = "EXTENDED_BREAKOUT_HALF_SIZE"
EXTENDED_BREAKOUT_FACTOR = Decimal("0.5")
EXTENDED_BREAKOUT_REGIMES = frozenset({"strong_bull", "moderate_bull"})  # the regimes the prompt names


def extended_breakout_size(agent, base, scenario, *, ticker, price, logger=None):
    """{"base", "sized", "factor", "reason", ...} for a 2a entry more than MAX_CHASE above the confirmed
    52-week high in a bull regime, else None. Kill switch MICRO_SPLIT_EXTENDED_BREAKOUT_HALF (default on).

    The high is the one the trend facts showed the BUY agent; when it is unknown the size is unchanged.
    """
    if os.getenv("MICRO_SPLIT_EXTENDED_BREAKOUT_HALF", "true").strip().lower() in {"0", "false", "no", "off"}:
        return None
    provenance = scenario.get("target_provenance")
    if not isinstance(provenance, dict) or provenance.get("source_type") != "oneil_breakout":
        return None
    regime = scenario.get("_deterministic_market_regime")
    if regime not in EXTENDED_BREAKOUT_REGIMES:
        return None
    from prism_core.breakout_facts import MAX_CHASE
    try:
        high = Decimal(str(((getattr(agent, "_buy_risk_inputs", None) or {}).get(ticker) or {}).get("high52")))
        price = Decimal(str(price))
    except ArithmeticError:
        high = None
    if high is None or not high.is_finite() or high <= 0 or not price.is_finite():
        if logger:
            logger.warning("[MICRO_SPLIT] %s extended breakout size skipped: confirmed 52-week high unknown", ticker)
        return None
    if price <= high * Decimal(str(MAX_CHASE)):
        return None
    base = _dec(base)
    sized = (base * EXTENDED_BREAKOUT_FACTOR).quantize(Decimal("0.0001"), rounding=ROUND_DOWN)
    return {"base": str(base), "sized": str(_dec(sized)), "factor": str(EXTENDED_BREAKOUT_FACTOR),
            "reason": EXTENDED_BREAKOUT_REASON, "regime": regime, "high52": str(high)}


# First-buy half size (user decision 2026-12-03): a regular first entry in a listed market starts at half
# of its size after the conviction tilt. Rollback = empty MICRO_SPLIT_FIRST_HALF_MARKETS.
FIRST_HALF_REASON = "FIRST_HALF_SIZE"
FIRST_HALF_FACTOR = Decimal("0.5")


def first_half_markets():
    return {m.strip().upper() for m in os.getenv("MICRO_SPLIT_FIRST_HALF_MARKETS", "US").split(",") if m.strip()}


def first_half_size(base, market):
    """{"base", "sized", "factor", "reason"} halving ``base`` for a listed market, else None."""
    if str(market).upper() not in first_half_markets():
        return None
    base = _dec(base)
    sized = (base * FIRST_HALF_FACTOR).quantize(Decimal("0.0001"), rounding=ROUND_DOWN)
    return {"base": str(base), "sized": str(_dec(sized)), "factor": str(FIRST_HALF_FACTOR),
            "reason": FIRST_HALF_REASON}


# Long-bear first buy (user decision 2026-12-07): after a session with the S&P 500 below its falling 200-session
# average (prism_core.deceptive_bull.long_bear) a regular first entry in a listed market starts at the factor x
# its size after every adjustment above (the first-buy half x 0.5 = a quarter). Like the first-buy half the
# allocation itself is reduced, so the add rails judge their steps from the reduced first leg.
# Rollback = empty LONG_BEAR_FIRST_BUY_HALF_MARKETS.
LONG_BEAR_REASON = "LONG_BEAR_FIRST_BUY"


def long_bear_first_size(base, market, state):
    """Ledger record of one regular first buy, or None when the switch is off for the market.

    ``state`` is the caller's index reading {"long_bear": True/False/None, "index_vs_ma200", "ma200_change_20"}.
    The record is {"applied", "factor", "index_vs_ma200", "ma200_change_20", "reason"}; only an applied one
    (True) also carries "base" and "sized". Unknown (None) is recorded and never resizes.
    """
    from prism_core import deceptive_bull

    if str(market).upper() not in deceptive_bull.long_bear_markets():
        return None
    factor = Decimal(str(deceptive_bull.long_bear_factor()))
    record = {"applied": state.get("long_bear"), "factor": str(factor),
              "index_vs_ma200": state.get("index_vs_ma200"), "ma200_change_20": state.get("ma200_change_20"),
              "reason": LONG_BEAR_REASON}
    if record["applied"] is not True:
        return record
    base = _dec(base)
    sized = (base * factor).quantize(Decimal("0.0001"), rounding=ROUND_DOWN)
    if sized <= 0:  # nothing left to buy at this precision: keep the usual size
        return dict(record, applied=False)
    return dict(record, base=str(base), sized=str(_dec(sized)))


# H-1109-kr-reentry-bull-size SHADOW (2026-11-09, user approval): record what the first re-entry size
# would be under regime sizing (bull 1.0; sideways/bear 0 or 0.5). Observation only, never the order.
REGIME_SHADOW_ID = "H-1109-reentry-regime-size"
_BULL = {"parabolic", "strong_bull", "moderate_bull"}
_BEAR = {"moderate_bear", "strong_bear"}
REGIME_SHADOW_ARMS = {"bull1_else0": {"bull": "1", "sideways": "0", "bear": "0"},
                      "bull1_else05": {"bull": "1", "sideways": "0.5", "bear": "0.5"}}
# 2026-11-10 (H-1110, US): arms that split bull by K8b bull age (early = first 20 sessions). The early-bull
# block itself is LIVE in reentry_v3_live.plan; these record what the later bull / bear sizes would be.
K8B_AGE_ARMS = {"early0_late1_else05": {"early": "0", "late": "1", "sideways": "0.5", "bear": "0.5"},
                "early0_late05_bear1": {"early": "0", "late": "0.5", "sideways": "0.5", "bear": "1"}}


def regime_size_shadow(base, scenario, reentry_size=None):
    """Hypothetical first re-entry sizes per regime arm, or None when off or not a re-entry.

    A missing or unknown regime stays MISSING (no arm sizes), never a default bucket.
    """
    if os.getenv("REENTRY_REGIME_SIZE_SHADOW", "false").strip().lower() not in {"1", "true", "yes", "on"}:
        return None
    meta = (scenario or {}).get("reentry") if isinstance(scenario, dict) else None
    if not isinstance(meta, dict) or not meta.get("version"):
        return None
    regime = scenario.get("_deterministic_market_regime")
    bucket = ("bull" if regime in _BULL else "bear" if regime in _BEAR else "sideways" if regime == "sideways"
              else None)
    base = _dec(base)
    out = {"id": REGIME_SHADOW_ID, "regime": regime, "bucket": bucket or "MISSING", "base": str(base),
           "applied_factor": (reentry_size or {}).get("factor", "1"),
           "applied": (reentry_size or {}).get("sized", str(base))}
    sized = lambda f: str((base * Decimal(f)).quantize(Decimal("0.0001"), rounding=ROUND_DOWN).normalize())  # noqa: E731
    if bucket:
        out["arms"] = {name: {"factor": f[bucket], "sized": sized(f[bucket])} for name, f in REGIME_SHADOW_ARMS.items()}
        age = (meta.get("k8b") or {}).get("bull_age")
        cell = bucket if bucket != "bull" else None if not isinstance(age, int) else "early" if age <= 20 else "late"
        out["k8b_bull_age"] = age
        if cell:                             # bull without a K8b age stays MISSING for the age arms
            out["arms"].update({name: {"factor": f[cell], "sized": sized(f[cell])} for name, f in K8B_AGE_ARMS.items()})
    return out


def _safe_regime_shadow(base, scenario, reentry_size):
    try:
        return regime_size_shadow(base, scenario, reentry_size)
    except Exception:  # noqa: BLE001 - the shadow record must never change the live entry
        return None


def entry_record(*, plan, unit_amount, market, entered_at, tilt=None, reentry_size=None, regime_shadow=None,
                 breakout_size=None, first_half=None, leader=None, long_bear=None):
    """The micro_split block stored on the new holding's scenario.

    With a conviction ``tilt`` the first leg and the allocation are the tilted value and the
    tilt is recorded next to the B3 plan hash (which still describes the base initial).
    """
    sized = breakout_size or reentry_size
    initial = (first_half["sized"] if first_half else tilt["tilted"] if tilt
               else sized["sized"] if sized else plan["initial_nominal"])
    if (long_bear or {}).get("sized"):
        initial = long_bear["sized"]
    block = {"contract": CONTRACT, "policy_version": plan["policy_version"], "plan_hash": plan["plan_hash"],
             "market": str(market).upper(), "unit_amount": str(_dec(unit_amount)), "allocation": str(_dec(initial)),
             "legs": [{"kind": "INITIAL", "allocation": str(_dec(initial)),
                       "price": str(_dec(plan["entry_reference"])), "at": entered_at}]}
    if tilt:
        block["conviction_tilt"] = dict(tilt)
    if reentry_size:
        block["reentry_size"] = dict(reentry_size)
    if breakout_size:
        block["breakout_size"] = dict(breakout_size)
    if first_half:
        block["first_half_size"] = dict(first_half)
    if long_bear:  # applied True/False/None and the index measures
        block["long_bear_first_buy"] = dict(long_bear)
    if leader:  # applied True/False/None and the rank; only an applied one carries the extra
        block["leader_first_buy"] = dict(leader)
        if leader.get("extra"):
            block["legs"][0]["extra_allocation"] = leader["extra"]
    if regime_shadow:
        block["reentry_regime_shadow"] = dict(regime_shadow)
    # Why the first size is what it is (observation only; the plan hash above freezes the same values).
    setup = plan.get("setup") or {}
    block["sizing"] = {k: (str(v) if v is not None else None) for k, v in (
        ("atr14", setup.get("atr14")), ("stop_proxy", plan.get("stop_proxy")),
        ("initial_stop", plan.get("initial_stop")), ("risk_limit", plan.get("risk_limit")),
        ("initial_nominal", plan.get("initial_nominal")))}
    return block


def record(scenario):
    block = (scenario or {}).get(SCENARIO_KEY) if isinstance(scenario, dict) else None
    return block if isinstance(block, dict) and block.get("contract") == CONTRACT else None


def allocation(scenario):
    """Current slot allocation of a micro-split holding, or None for legacy rows."""
    block = record(scenario)
    if block is None:
        return None
    try:
        value = _dec(block["allocation"])
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return None
    return float(value) if value <= 1 else None


def leg_extra(leg):
    """Slot weight a leader first buy bought on top of the leg's plan allocation (first leg only), else 0."""
    return Decimal(str(leg.get("extra_allocation") or 0))


def leg_weight(leg):
    """Slot weight the leg bought: its plan allocation plus what it bought on top of the slot (a leader first
    buy on the first leg; a late add of prism_core.rail_add, whose plan allocation is 0)."""
    return _dec(Decimal(str(leg["allocation"])) + leg_extra(leg))


def extra_weight(block):
    """Slot weight the row bought on top of its plan allocation, over all legs."""
    return sum((leg_extra(leg) for leg in block["legs"]), Decimal(0))


def leader_extra_shares(block):
    """Whole shares ordered on top of the plan allocation (a leader first buy, a late add; 0 without one),
    sized like prism_core.loop_row_split.row_ledger_quantity sizes the leg."""
    from prism_core.order_budget import whole_share_quantity

    total = 0
    for leg in block["legs"]:
        if not leg_extra(leg):
            continue
        price = float(leg.get("order_price") or leg["price"])
        total += whole_share_quantity(scaled_cash(block["unit_amount"], leg_weight(leg), block["market"]), price)
        if Decimal(str(leg["allocation"])) > 0:
            total -= whole_share_quantity(scaled_cash(block["unit_amount"], leg["allocation"], block["market"]), price)
    return total


def weighted_entry(legs):
    """Cost-weighted entry: weight-weighted harmonic mean of leg prices."""
    total = sum((leg_weight(leg) for leg in legs), Decimal(0))
    units = sum((leg_weight(leg) / _dec(leg["price"]) for leg in legs), Decimal(0))
    return total / units


def sold_weight(block):
    """Slot weight (at cost) sold from the open row since it was bought (prism_core.partial_sale), else 0."""
    return sum((_dec(sale["allocation"]) for sale in block.get("sold") or []), Decimal(0))


def held(block):
    """(slot weight at cost, weight / price units) the row holds now: its legs minus the parts sold since.

    ``allocation`` and the legs stay what was bought, which is what the add rules size against, so an add
    never buys a sold part back. Without a sale, weight / units is ``weighted_entry`` of the legs."""
    sold = block.get("sold") or []
    weight = sum((leg_weight(leg) for leg in block["legs"]), Decimal(0)) - sold_weight(block)
    units = (sum((leg_weight(leg) / _dec(leg["price"]) for leg in block["legs"]), Decimal(0))
             - sum((_dec(sale["allocation"]) / _dec(sale["entry_price"]) for sale in sold), Decimal(0)))
    return weight, units


def average_entry(block):
    """Cost-weighted entry of what the row holds now (``weighted_entry`` of the legs until an add follows a sale)."""
    weight, units = held(block)
    return weight / units


def sold_profit(block):
    """Realized return of the parts sold while the row stayed open, in percent of one slot (0 without a sale)."""
    return float(sum((_dec(sale["allocation"]) * (_dec(sale["price"]) / _dec(sale["entry_price"]) - 1) * 100
                      for sale in block.get("sold") or []), Decimal(0)))


FOLDED = "sold_in_profit_rate"  # on a closed row: its profit_rate and weight are those of the whole position


def position_profit_rate(profit_rate, scenario):
    """Return of the whole position when its row closes: the parts sold earlier and the rest sold now, weighted
    at cost (user decision 2026-12-28: one position counts once). ``profit_rate`` unchanged without a sale."""
    try:
        block = record(json.loads(scenario) if isinstance(scenario, str) else scenario)
        if block is None or not block.get("sold"):
            return profit_rate
        weight = float(held(block)[0])
        return (float(profit_rate) * weight + sold_profit(block)) / (weight + float(sold_weight(block)))
    except Exception:  # noqa: BLE001 - never block an exit over its bookkeeping
        return profit_rate


def apply_add(scenario, *, delta, price, at, bar_end, intent_id=None, extra=None, above_slot=False):
    """Return (new_scenario, new_buy_price) after an in-slot add; never above one slot.

    ``extra`` (scenario id, lens, plan hash, session) is recorded on the add leg. ``above_slot`` (the late
    add of prism_core.rail_add) records the leg on top of the slot instead: the row's allocation stays.
    """
    updated = deepcopy(scenario)
    block = record(updated)
    if block is None:
        raise ValueError("not a micro-split holding")
    target = _dec(block["allocation"]) + (0 if above_slot else _dec(delta))
    if target > 1:
        raise ValueError("add would exceed one slot")
    if any(leg.get("bar_end") == bar_end for leg in block["legs"]):
        raise ValueError("bar already used for an add")
    size = dict(allocation="0", extra_allocation=str(_dec(delta))) if above_slot else dict(allocation=str(_dec(delta)))
    block["legs"].append(dict(extra or {}, kind="ADD", **size, price=str(_dec(price)), at=at,
                              bar_end=bar_end, intent_id=intent_id))
    block["allocation"] = str(target)
    weight, units = held(block)  # after a partial sale the average is that of what is still held
    return updated, float(weight / units)


def display(scenario):
    """Short Korean label for messages/dashboard, e.g. '비중 35%' or '비중 80% (35%→80%)'."""
    block = record(scenario)
    if block is None:
        return None
    extra = float(leg_extra(block["legs"][0]))  # a leader first buy shows what it really holds
    current = round((float(block["allocation"]) + float(extra_weight(block))) * 100)  # with a late add on top
    first = round((float(block["legs"][0]["allocation"]) + extra) * 100)
    sold = block.get("sold") or []
    if sold and block.get(FOLDED):  # a closed row weighs everything it bought
        path = f"{first}%→{current}%, " if current != first else ""
        return f"비중 {current}% ({path}일부 매도 {len(sold)}회 포함)"
    if sold:  # bought up to ``current``, part of it sold since
        path = f"{first}%→{current}%, " if current != first else f"{current}%에서 "
        return f"비중 {round(float(held(block)[0]) * 100)}% ({path}일부 매도 {len(sold)}회)"
    return f"비중 {current}%" if current == first else f"비중 {current}% ({first}%→{current}%)"


def prepare_entry(agent, *, market, ticker, current_price, scenario, decision_ref, account, logger=None,
                  trigger_type=None, pyramid_row=None, leader=None, long_bear=None):
    """Size a LIVE first entry: (plan, cash_amount, scenario_with_record) or (None, None, scenario).

    Called with the refreshed execution price, before the strategy row and the
    broker order. When LIVE is off or the plan cannot be built (no ATR/stop),
    the legacy full-slot entry is unchanged and the reason is logged. A top setup
    (scenario buy_score >= 8 and a strong ``trigger_type``) starts with the conviction
    tilt; callers pass no trigger type for entries outside the regular batch (re-entry,
    pyramid rows). ``pyramid_row`` (prism_core.pyramid_ledger.lineage: entry_no 2/3, parent rows and
    traces) marks a #288 pyramid row on the block. ``leader`` is the (leader, rank) pair of
    prism_core.leader_first_buy.leader_rank for a regular first buy (None elsewhere): a leader's first
    leg is bought at the factor x its size, after every other adjustment. ``long_bear`` is the index
    reading for ``long_bear_first_size`` on a regular first buy (None elsewhere).
    """
    if pyramid_row:
        # A pyramid row is a plain first entry linked by origin/parent traces: never re-entry sizing.
        scenario = {k: v for k, v in scenario.items() if k != "reentry"}
    if not live_enabled(market):
        return None, None, scenario
    try:
        from observability.b3_ae_capture import build_plan
        unit = (account or {}).get("buy_amount_krw" if str(market).upper() == "KR" else "buy_amount_usd")
        plan = build_plan(agent, market=str(market).upper(), ticker=ticker, entry_price=current_price,
                          stop_loss=scenario.get("stop_loss"), decision_ref=decision_ref)
        # Regular first entries only: re-entries and pyramid rows keep their own sizing.
        half = None if pyramid_row or scenario.get("reentry") else extended_breakout_size(
            agent, plan["initial_nominal"], scenario, ticker=ticker, price=current_price, logger=logger)
        tilt = None if half else conviction_tilt(plan["initial_nominal"], market=market,
                                                 buy_score=scenario.get("buy_score"), trigger_type=trigger_type)
        size = None if tilt or half else reentry_first_size(plan["initial_nominal"], scenario, market)
        # After the tilt; the extended-breakout half already halved its entry (never compounded).
        first = None if pyramid_row or scenario.get("reentry") or half else first_half_size(
            tilt["tilted"] if tilt else plan["initial_nominal"], market)
        initial = first["sized"] if first else tilt["tilted"] if tilt else (
            (half or size)["sized"] if (half or size) else plan["initial_nominal"])
        bear = None if long_bear is None or pyramid_row or scenario.get("reentry") else long_bear_first_size(
            initial, market, long_bear)
        if (bear or {}).get("sized"):
            initial = bear["sized"]
        lead = None if leader is None or pyramid_row or scenario.get("reentry") else first_buy_size(
            initial, market, *leader)
        cash = scaled_cash(unit, lead["sized"] if (lead or {}).get("extra") else initial, market)
        updated = dict(scenario)
        updated[SCENARIO_KEY] = entry_record(plan=plan, unit_amount=unit, market=market,
                                             entered_at=plan["created_at"], tilt=tilt, reentry_size=size,
                                             breakout_size=half, first_half=first, leader=lead, long_bear=bear,
                                             regime_shadow=None if tilt or half else _safe_regime_shadow(
                                                 plan["initial_nominal"], scenario, size))
        if pyramid_row:
            updated[SCENARIO_KEY]["pyramid_row"] = dict(pyramid_row)
        attach_buy_add_plan(updated, market=market, ticker=ticker, raw=updated.pop("add_plan", None), logger=logger)
        if logger:
            logger.warning("[MICRO_SPLIT][%s] %s initial=%s b3_initial=%s tilt=%s leader=%s long_bear=%s cash=%s",
                           market, ticker, initial, plan["initial_nominal"], (tilt or {}).get("reason"), lead,
                           (bear or {}).get("applied"), cash)
        return plan, cash, updated
    except Exception as error:  # noqa: BLE001 - legacy full slot when B3 cannot size the entry
        if logger:
            logger.warning("[MICRO_SPLIT][%s] %s unavailable, legacy full slot: %s", market, ticker, error)
        return None, None, scenario


def attach_buy_add_plan(scenario, *, market, ticker, raw, logger=None):
    """Validate the BUY agent's ``add_plan`` and store it on the new micro_split block (in place).

    An invalid or missing plan leaves the position without adds until the next
    holdings review provides one. With a conviction tilt the targets (written for the
    volatility initial, since the prompt never mentions the tilt) are rebased by
    (tilted - base) before the usual validation.
    """
    from prism_core import add_plan

    block = scenario[SCENARIO_KEY]
    created = block["legs"][0]["at"]
    tilt = block.get("conviction_tilt") or {}
    rebase = _dec(tilt["tilted"]) - _dec(tilt["base"]) if tilt.get("tilted") else None
    if raw is None:
        plan, issues = None, [{"id": None, "reason": "PLAN_MISSING"}]
    else:
        plan, issues = add_plan.validate_plan(
            raw, market=market, source="BUY", created_at=created, valid_for=add_plan.buy_valid_for(market, created),
            allocation=block["allocation"], last_step=block["allocation"], rebase=rebase)
    add_plan.store(block, plan, issues, raw=raw, source="BUY", created_at=created)
    _emit_planned(market=market, ticker=ticker, position_id=None, block=block, plan=plan, issues=issues,
                  decision_id=scenario.get("_decision_id"))
    if logger:
        logger.warning("[MICRO_SPLIT][%s] %s add_plan source=BUY status=%s scenarios=%s dropped=%s", market, ticker,
                       (plan or {}).get("status", "INVALID"), [s["id"] for s in (plan or {}).get("scenarios", [])],
                       [i["reason"] for i in issues])
    return plan


def _emit_planned(*, market, ticker, position_id, block, plan, issues, decision_id=None):
    try:
        from observability.events import emit_event
        from prism_core.trace_ids import trade_trace
        scenarios = (plan or {}).get("scenarios", [])
        emit_event("micro_split.add_planned", service=f"prism-{str(market).lower()}-micro-split",
                   market=str(market).upper(), ticker=ticker, position_id=position_id, decision_id=decision_id,
                   trace_id=trade_trace(market, decision_id=decision_id, position_id=position_id, ticker=ticker),
                   attributes={"slot_allocation": float(block["allocation"]), "plan_hash": (plan or {}).get("plan_hash"),
                               "plan_status": (plan or {}).get("status", "INVALID"),
                               "plan_source": (plan or {}).get("source"), "valid_for": (plan or {}).get("valid_for"),
                               "scenario_ids": [s["id"] for s in scenarios],
                               "lens": sorted({x for s in scenarios for x in s["lens"]}),
                               "dropped": [i["reason"] for i in issues],
                               # Trigger levels and chase limits, so a blocked or missed add can be replayed
                               # after the holding row's plan history (last few sessions) is overwritten.
                               "scenarios": [{k: s.get(k) for k in ("id", "type", "trigger", "target_allocation",
                                                                    "max_chase_pct", "max_chase_pct_written")}
                                             for s in scenarios]})
    except Exception as error:  # noqa: BLE001 - observability never affects trading
        import logging
        logging.getLogger(__name__).warning("[MICRO_SPLIT][%s] add_planned event skipped: %s", market, error)


def pyramid_signal_fields(scenario):
    """Extra BUY signal fields for a micro-split pyramid row ({} otherwise); sizing stays position_fraction."""
    block = record(scenario)
    row = block.get("pyramid_row") if block is not None else None
    return {"entry_kind": "PYRAMID_ADD", "pyramid_entry_no": row.get("entry_no")} if isinstance(row, dict) else {}


def entry_message_block(scenario, market):
    """Korean buy-message lines for a micro-split entry (allocation and add scenarios), or []."""
    from prism_core import add_plan

    block = record(scenario)
    if block is None:
        return []
    pct = round(float(block["allocation"]) * 100)
    tilt = block.get("conviction_tilt") or {}
    base = round(float(tilt["base"]) * 100) if tilt.get("base") else None
    tilted = f" (상위 셋업 가중, 기본 {base}%에서 상향)" if base is not None else ""
    if (block.get("reentry_size") or {}).get("reason") == REENTRY_SIZE_REASON:
        tilted = f" (재진입 첫 비중 축소, 기본 {round(float(block['reentry_size']['base']) * 100)}%에서 하향)"
    if block.get("breakout_size"):
        tilted = f" (신고가 대비 5% 초과 진입, 기본 {round(float(block['breakout_size']['base']) * 100)}%에서 하향)"
    if block.get("first_half_size"):
        tilted = f" (첫 매수 절반, 기본 {round(float(block['first_half_size']['base']) * 100)}%에서 하향)"
    bear = block.get("long_bear_first_buy") or {}
    if bear.get("sized"):
        tilted += (f" (지수가 내려가는 200일선 아래, 첫 매수 {float(bear['factor']):g}배, "
                   f"{round(float(bear['base']) * 100)}%에서 하향)")
    lead = block.get("leader_first_buy") or {}
    if lead.get("extra"):
        pct = round(float(lead["sized"]) * 100)
        tilted += (f" (코스피 시가총액 {lead['rank']}위 첫 매수 {float(lead['factor']):g}배, "
                   f"{round(float(lead['base']) * 100)}%에서 상향)")
    plan = block.get("add_plan") or {}
    labels = [add_plan.scenario_label(s, market, "ko") for s in plan.get("scenarios") or []]
    if not plan_adds_enabled(market):
        adds = ["추가 매수는 현재 멈춰 있습니다"]
    elif labels:
        adds = labels
    else:
        adds = ["증액 조건은 다음 보유 점검에서 정합니다"]
    head = f"🧩 분할 매수: 1슬롯의 {pct}%로 시작{tilted}" + (", 조건 확인 시 증액" if labels and plan_adds_enabled(market) else "")
    return [head] + [f"  • {line}" for line in adds] + ["  • 손절 시 전량 매도"]


def _utc_now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def review_prompt_block(scenario, *, market, language, now=None, stop_loss=None):
    """Holdings-review appendix for a micro-split holding while LIVE is on, else ''."""
    if not live_enabled(market):
        return ""
    try:
        loaded = json.loads(scenario or "{}") if isinstance(scenario, str) else scenario
        block = record(loaded)
        if block is None:
            return ""
        from prism_core import add_plan, add_plan_prompts
        return add_plan_prompts.review_block(block, market=market, language=language,
                                             valid_for=add_plan.review_valid_for(market, now or _utc_now()),
                                             stop_loss=stop_loss, pulse=_market_pulse(market))
    except Exception:  # noqa: BLE001 - a broken record never breaks the sell review
        return ""


def _market_pulse(market):
    """(state, distribution_days, window) from the root cores/regime_policy (memoized per process), or None.

    Loaded by file path: inside the US process ``cores`` resolves to prism-us/cores. Fail-open.
    """
    try:
        import importlib.util
        import sys
        from pathlib import Path
        name = "prism_root_regime_policy"  # same module name the US tracker uses, so the cache is shared
        mod = sys.modules.get(name)
        if mod is None:
            spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parents[1] / "cores" / "regime_policy.py")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            try:
                spec.loader.exec_module(mod)
            except Exception:
                sys.modules.pop(name, None)
                raise
        detail = mod.get_market_pulse_detail(str(market).lower())
        return (detail.state, detail.distribution_days, detail.window) if detail else None
    except Exception:  # noqa: BLE001 - the pulse line is optional context
        return None


def add_plan_buy_block(agent, *, market, ticker, language):
    """BUY appendix asking for add_plan while micro-split LIVE is on, else ''."""
    if not live_enabled(market):
        return ""
    from prism_core import add_plan_prompts
    return add_plan_prompts.buy_block(market, language, expected_initial=_expected_initial(agent, market, ticker))


def _expected_initial(agent, market, ticker):
    """B3 first allocation estimated from the decision-time daily bars (None when unavailable)."""
    try:
        from datetime import datetime, timezone

        from observability.b3_ae_capture import atr14
        from prism_core.oneil_adaptive_policy import MARKETS, initial_sizing
        captured = (getattr(agent, "_decision_input_bars", {}) or {}).get(ticker)
        if not captured or captured.get("market") != str(market).upper():
            return None
        today = datetime.now(timezone.utc).astimezone(MARKETS[str(market).upper()][0]).date()
        atr, _ = atr14(captured["bars"], today)
        return float(initial_sizing(captured["bars"][-1]["close"], round(atr, 6))[1])
    except Exception:  # noqa: BLE001 - the estimate is optional prompt context
        return None


def apply_review(agent, *, market, row_id, ticker, decision, now=None, logger=None):
    """Store the review's next_session_add_plan on a micro-split holding (BEGIN IMMEDIATE row update).

    A sell decision cancels the stored plan (no add on a sell day). A missing key
    keeps the stored plan, which is valid for its own session only. Returns the status.
    """
    if not live_enabled(market) or row_id is None or not isinstance(decision, dict):
        return "SKIPPED"
    if getattr(agent, "_no_order_effects", None) is not None:
        return "SKIPPED"
    from prism_core import add_plan

    market, now = str(market).upper(), now or _utc_now()
    selling = bool(decision.get("should_sell"))
    raw = {"cancel": True, "reason": "SELL_DECISION"} if selling else decision.get("next_session_add_plan")
    if raw is None:
        return "NO_PLAN_KEY"
    agent.conn.commit()
    agent.conn.execute("BEGIN IMMEDIATE")
    try:
        row = agent.cursor.execute(_SCENARIO_SQL[market], (row_id,)).fetchone()
        scenario = json.loads((row[0] if row else None) or "{}")
        block = record(scenario)
        if block is None:
            agent.conn.rollback()
            return "NOT_MICRO_SPLIT"
        valid_for = add_plan.review_valid_for(market, now)
        if selling:  # a sell decision also cancels the plan of the session in progress
            valid_for = (block.get("add_plan") or {}).get("valid_for") or valid_for
        plan, issues = add_plan.validate_plan(
            raw, market=market, source="SELL_DECISION" if selling else "REVIEW", created_at=now,
            valid_for=valid_for, allocation=block["allocation"], last_step=add_plan.previous_step(block["legs"]))
        add_plan.store(block, plan, issues, raw=raw, source="REVIEW", created_at=now)
        agent.cursor.execute(_UPDATE_SQL[market], (json.dumps(scenario, ensure_ascii=False), row_id))
        agent.conn.commit()
    except Exception:
        agent.conn.rollback()
        raise
    _emit_planned(market=market, ticker=ticker, position_id=f"legacy:{market}:{row_id}", block=block, plan=plan,
                  issues=issues, decision_id=scenario.get("_decision_id"))
    status = (plan or {}).get("status", "INVALID")
    if logger:
        logger.warning("[MICRO_SPLIT][%s] %s row=%s add_plan source=REVIEW status=%s valid_for=%s dropped=%s", market,
                       ticker, row_id, status, valid_for, [i["reason"] for i in issues])
    return status


_ROW_SQL = {
    "KR": "SELECT id, ticker, company_name, account_key, scenario, buy_price, stop_loss FROM stock_holdings "
          "WHERE id=? AND ticker=? AND account_key=?",
    "US": "SELECT id, ticker, company_name, account_key, scenario, buy_price, stop_loss FROM us_stock_holdings "
          "WHERE id=? AND ticker=? AND account_key=?",
}
_UPDATE_SQL = {
    "KR": "UPDATE stock_holdings SET scenario=? WHERE id=?",
    "US": "UPDATE us_stock_holdings SET scenario=? WHERE id=?",
}
_SCENARIO_SQL = {
    "KR": "SELECT scenario FROM stock_holdings WHERE id=?",
    "US": "SELECT scenario FROM us_stock_holdings WHERE id=?",
}


def record_add_leg(agent, *, market, row_id, bar_end, **fields):
    """Store order facts on an add leg (``bar_end``): ``order_cash`` (a fill-to-target notional, or 0
    when rejected) and ``decision_id`` (the order intent's source decision id, which the post-close
    fill check matches to write ``filled_qty``).

    Per-row exit quantities (prism_core.loop_row_split) size a leg from its allocation delta; a
    fill-to-target add orders more than that and a rejected add nothing, so the leg keeps what it
    actually ordered. Never raises.
    """
    conn = None
    try:
        market, conn = str(market).upper(), agent.conn
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(_SCENARIO_SQL[market], (int(row_id),)).fetchone()
        scenario = json.loads(row[0]) if row and row[0] else None
        block = record(scenario)
        leg = next((leg for leg in (block or {}).get("legs", []) if leg.get("bar_end") == bar_end), None)
        if leg is None:
            conn.rollback()
            return False
        leg.update({key: str(value) for key, value in fields.items()})
        conn.execute(_UPDATE_SQL[market], (json.dumps(scenario, ensure_ascii=False), int(row_id)))
        conn.commit()
        return True
    except Exception:  # noqa: BLE001 - the leg delta stays the sizing basis
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.rollback()
        return False


def record_leg_fill(conn, *, market, row_id, symbol, account_key, decision_id, filled_qty):
    """Store the broker-confirmed ``filled_qty`` on one ledger leg after the close; never raises.

    ``decision_id`` set: the add leg that recorded it; None: the row's INITIAL leg. A row that is
    gone, belongs to another ticker/account or has no such leg is left alone (returns False).
    Per-row exit quantities then count shares bought instead of shares ordered.
    """
    try:
        market = str(market).upper()
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(_ROW_SQL[market], (int(row_id), symbol, account_key)).fetchone()
        scenario = json.loads(row[4]) if row and row[4] else None
        legs = (record(scenario) or {}).get("legs") or []
        if decision_id is None:
            leg = legs[0] if legs and legs[0].get("kind") == "INITIAL" else None
        else:
            leg = next((leg for leg in legs if leg.get("decision_id") == decision_id), None)
        if leg is None or leg.get("filled_qty") == str(int(filled_qty)):
            conn.rollback()
            return False
        leg["filled_qty"] = str(int(filled_qty))
        conn.execute(_UPDATE_SQL[market], (json.dumps(scenario, ensure_ascii=False), int(row_id)))
        conn.commit()
        return True
    except Exception:  # noqa: BLE001 - the ordered quantity stays the basis
        with contextlib.suppress(Exception):
            conn.rollback()
        return False


def record_order_price(agent, *, market, row_id, price, logger=None):
    """Store the price that sized the first leg's broker order (``legs[0].order_price``).

    The US path re-quotes at the broker after the strategy row is written, so the order can be
    sized at another price than the leg; per-row exit quantities (prism_core.loop_row_split) use
    it. Legacy rows and an unreadable row are left alone. Never raises (observation of the order).
    """
    conn = None
    try:
        market, price, conn = str(market).upper(), _dec(price), agent.conn
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")  # same guard as a worker add: no lost leg
        row = conn.execute(_SCENARIO_SQL[market], (int(row_id),)).fetchone()
        scenario = json.loads(row[0]) if row and row[0] else None
        block = record(scenario)
        if block is None or block["legs"][0].get("order_price") == str(price):
            conn.rollback()
            return False
        block["legs"][0]["order_price"] = str(price)
        conn.execute(_UPDATE_SQL[market], (json.dumps(scenario, ensure_ascii=False), int(row_id)))
        conn.commit()
        return True
    except Exception as error:  # noqa: BLE001 - the leg price stays the sizing basis
        if conn is not None:
            with contextlib.suppress(Exception):  # a failed rollback must not hide the original error
                conn.rollback()
        if logger:
            logger.warning("[MICRO_SPLIT][%s] order price not recorded for row %s: %s", market, row_id, error)
        return False


def add_order_status(result, market):
    """Plain order status for the add message (reason codes stay in logs and the add_executed event)."""
    if result.get("success"):
        return "주문 접수(체결은 별도 확인)"
    if result.get("reason_code") == "micro_split_add_below_one_share":
        return "1주 미만이라 주문하지 않았습니다(전략 비중에는 반영)"
    return "주문이 접수되지 않았습니다(전략 비중에는 반영)"


def _checked_at(market, now):
    """'12/29 09:55' (Korea) or '12/29 10:05 뉴욕 시각': when the add's price was checked; '' when unreadable."""
    from prism_core.add_plan import SESSIONS, _time

    try:
        local = _time(now).astimezone(SESSIONS[market][0])
    except (TypeError, ValueError):  # the order is already out: never lose its message over a clock string
        return ""
    return f"{local:%m/%d %H:%M}" + (" 뉴욕 시각" if market == "US" else "")


def add_message(*, market, company_name, ticker, before, after, price, average, order_status, scenario=None,
                stop_loss=None, now=None):
    """Telegram text for an executed in-slot add, in Korean for both markets (the US channel is Korean too).

    The reason shows only what the code checked for this add (level, price, time). The plan's own free text
    was written the session before, so it is never shown as a fact of today."""
    from prism_core.add_plan import TYPE_LABELS

    old, new = round(before * 100), round(after * 100)
    us = str(market).upper() == "US"

    def money(value):
        return f"${value:,.2f}" if us else f"{value:,.0f}원"

    why = ""
    if scenario:
        name = TYPE_LABELS.get(scenario.get("scenario_type"), ("", ""))[0]
        at, level = _checked_at("US" if us else "KR", now), scenario.get("trigger_price")
        checked = f"확인 가격 {money(price)}" + (f"({at})" if at else "") + "\n"
        if name:
            # the repeated add of an acceleration session re-checks gain and volume, not the condition itself
            earlier = "오늘 앞서 " if scenario.get("repeat") else ""
            why = f"근거: {earlier}{name} 조건 확인 — " + (f"기준 가격 {money(level)}, " if level else "") + checked
        if scenario.get("rail") == "ACCELERATION":
            accel = scenario.get("acceleration") or {}
            gain, pace = accel.get("gain_pct"), accel.get("volume_pace")
            facts = (f" (최초 매수가 대비 +{gain:.1f}%, 거래량 평소의 {pace:.1f}배)"
                     if gain is not None and pace else "")
            why += f"가속 구간: 오늘 두 번째 추가 매수{facts}\n"
        if scenario.get("rail") in ("RAIL_ADD", "LATE_ADD"):  # the level was met by the previous session's close
            gain, close = scenario.get("gain_pct"), scenario.get("trigger_close")
            facts = f"최초 매수가 대비 +{gain:.1f}% 마감, " if gain is not None else ""
            late = scenario["rail"] == "LATE_ADD"
            kind = "크게 오른 종목 추가 매수(1슬롯을 넘는 몫)" if late else f"상승 단계 추가 매수 {scenario.get('rail_step')}단계"
            why += f"근거: 직전 거래일 {facts}그 전날 강세장 → {kind}\n"
            why += (f"기준 가격 {money(level)}(직전 거래일 종가 {money(close)}), 오늘 " if level and close else "") + checked
            if late:
                why += "이 몫은 매수가보다 5% 내려 마감하면 다음 거래일에 이 몫만 매도합니다.\n"
    stop = f"손절가: {money(float(stop_loss))} (손절 시 전량 매도)\n" if stop_loss else ""
    return (f"📈 추가 매수(비중 확대): {company_name}({ticker})\n"
            f"비중: {old}% → {new}% (1슬롯 기준)\n추가 매수가: {money(price)}\n"
            f"평균 매수가: {money(average)}\n{stop}{why}주문: {order_status}\n")


def add_signal_fields(*, market, campaign, meta, before, after, price, stop_loss, result, signal_id):
    """Payload of the ADD trading signal (Redis/GCP). ``delta_fraction`` is of one slot, the same basis as a
    BUY's ``position_fraction``; ``signal_id`` is unique per add (the order intent's decision id)."""
    return {"market": str(market).upper(), "signal_id": signal_id, "position_id": campaign["position_id"],
            "allocation_before": round(float(before), 4), "allocation_after": round(float(after), 4),
            "delta_fraction": round(float(after) - float(before), 4), "limit_price": price,
            "stop_loss": float(stop_loss) if stop_loss else None, "scenario_type": meta.get("scenario_type"),
            "acceleration": meta.get("rail") == "ACCELERATION", "trade_success": bool(result.get("success")),
            "trade_message": str(result.get("message") or "")[:200]}


def ticker_signal_fields(agent, *, market, symbol, account_key, row_id, before, after):
    """ticker_allocation_before/after and ticker_rows of an ADD ({} when the rows are unreadable).

    Why (2026-11-08): with pyramid rows a subscriber sees only the broker's ticker total, so a row's
    own allocation_after looked already filled and every pyramid-row add was skipped there.
    """
    from prism_core.loop_row_split import _ROWS_SQL
    try:
        rows = _own_cursor(agent).execute(_ROWS_SQL[market], (symbol, account_key)).fetchall()
        others = sum(slot_fraction(json.loads(r[1] or "{}")) for r in rows if int(r[0]) != int(row_id))
        count = len(rows) if any(int(r[0]) == int(row_id) for r in rows) else len(rows) + 1
    except Exception:  # noqa: BLE001 - unknown stays absent; subscribers fall back to the row
        return {}
    return {"ticker_allocation_before": round(others + float(before), 4),
            "ticker_allocation_after": round(others + float(after), 4), "ticker_rows": count}


async def publish_add_signal(*, ticker, company_name, price, fields):
    """Publish the ADD on Redis Streams and GCP Pub/Sub; best effort, never raises.

    Each publisher no-ops when unconfigured and refuses when PRISM_DISABLE_SIGNAL_PUBLISH is set
    (messaging/publish_guard.py)."""
    import logging

    for name in ("redis", "gcp_pubsub"):
        try:
            # Static imports (no dynamic module names); an unavailable publisher only skips itself.
            if name == "redis":
                from messaging import redis_signal_publisher as module
            else:
                from messaging import gcp_pubsub_signal_publisher as module
            await module.publish_add_signal(ticker=ticker, company_name=company_name, price=price, fields=fields)
        except Exception as error:  # noqa: BLE001 - a signal failure never affects the recorded add
            logging.getLogger(__name__).warning("[MICRO_SPLIT] add signal via %s failed (non-critical): %s",
                                                name, error)


def primary_account_key(agent):
    """Account key of the primary (first configured) account, or None."""
    accounts = getattr(agent, "account_configs", None) or []
    return accounts[0].get("account_key") if accounts and isinstance(accounts[0], dict) else None


async def execute_add(agent, *, market, campaign, decision, now, chat_id=None):
    """Apply a qualified add-plan add LIVE: holding row (strategy ledger) -> KIS add order -> message/event.

    Only scenario-based decisions (``decision["add_plan"]``) are executed, and only
    while the row still carries the same plan; the key (plan session + scenario id)
    is the leg's ``bar_end``, so a scenario adds at most once per session (plus one
    ``:acceleration`` continuation in an ACCELERATION session, recorded as ``rail``).
    The holding row's scenario is updated first and independently of the broker
    fill, like the legacy entry. ``buy_price`` stays the initial entry (positions
    mirror, -7% stop basis and SHADOW parity); the cost-weighted entry is recorded
    at exit by ``exit_basis``. The order notional fills the broker
    holding up to the ticker allocation (the slot delta when the holding is unknown), or with
    ``MICRO_SPLIT_ADD_CATCH_UP_MARKETS`` the money paid up to what the ledger put in (``catch_up_cash``).
    """
    from observability.events import emit_event
    from prism_core import rail_add
    from prism_core.execution_service import ExecutionService
    from prism_core.oneil_adaptive_policy import _hash
    from prism_core.order_budget import whole_share_quantity
    from prism_core.order_intents import OrderIntent

    market = str(market).upper()
    meta = decision.get("add_plan")
    # The bull add rail (prism_core/rail_add.py) has no AI plan: no plan hash to match, sized here.
    rail = isinstance(meta, dict) and meta.get("rail") == rail_add.RAIL
    if rail and not rail_add.enabled(market):
        return {"status": "RAIL_OFF"}
    # The late add (prism_core/rail_add.py) is bought on top of the slot, sized here like the rail.
    late = isinstance(meta, dict) and meta.get("rail") == rail_add.LATE
    if late and not rail_add.late_enabled(market):
        return {"status": "LATE_OFF"}
    if not (rail or late) and (not isinstance(meta, dict) or not meta.get("plan_hash") or not meta.get("scenario_id")):
        return {"status": "NOT_A_PLAN_ADD"}  # the fixed ladder never orders LIVE
    row_id = int(str(campaign["position_id"]).rsplit(":", 1)[1])
    account = next(a for a in agent.account_configs if a.get("account_key") == campaign["account_key"])
    agent._set_active_account(account)
    agent.conn.commit()
    agent.conn.execute("BEGIN IMMEDIATE")
    try:
        row = agent.cursor.execute(_ROW_SQL[market], (row_id, campaign["symbol"], campaign["account_key"])).fetchone()
        if row is None:
            agent.conn.rollback()
            return {"status": "ROW_MISSING"}
        row = dict(row)
        scenario = json.loads(row["scenario"] or "{}")
        block = record(scenario)
        if block is None:
            agent.conn.rollback()
            return {"status": "NOT_MICRO_SPLIT"}
        from prism_core.add_plan import plan_for_session
        if late:
            # shortcut: slots are counted unscaled (US rows carry no account-slot stamp), rescale before a KR use
            free = getattr(agent, "max_slots", 10) - used_slots(r[0] for r in agent.cursor.execute(
                _ACCOUNT_SCENARIOS_SQL[market], (campaign["account_key"],)).fetchall())
            step = (rail_add.late_step(sum(leg_weight(leg) for leg in block["legs"]), free)
                    if rail_add.eligible(block) and rail_add.late_leg(block) is None else None)
            if step is None:  # a pyramid row, a second late add, or no room in the row or the account
                agent.conn.rollback()
                return {"status": "LATE_NO_STEP"}
            target = _dec(block["allocation"]) + step
        elif rail:
            target = rail_add.target(block) if rail_add.eligible(block) else None
            if target is None:  # a pyramid row, or no room for a step after another add
                agent.conn.rollback()
                return {"status": "RAIL_NO_STEP"}
        elif (plan_for_session(block, meta.get("session")) or {}).get("plan_hash") != meta["plan_hash"]:
            agent.conn.rollback()
            return {"status": "PLAN_CHANGED"}
        else:
            # with a held late leg the row is full at one slot together with it (prism_core.rail_add)
            target = min(_dec(decision["target_allocation"]), rail_add.slot_ceiling(block))
            if target - _dec(block["allocation"]) < rail_add.MIN_STEP:
                agent.conn.rollback()
                return {"status": "LATE_LEG_ROOM"}
        before = float(block["allocation"])
        delta = target - _dec(block["allocation"])
        if not late and market in money_slot_markets():  # rows may exceed MAX_SLOTS, so the add itself keeps weight <= MAX_SLOTS
            from prism_core.account_slots import row_scale
            hard_max = getattr(agent, "max_slots", 10)
            money = hard_max if getattr(agent, "account_slots", None) else None  # KR with KR_ACCOUNT_SLOTS on
            used = used_slots((r[0] for r in agent.cursor.execute(_ACCOUNT_SCENARIOS_SQL[market],
                                                                  (campaign["account_key"],)).fetchall()), money)
            # the add is sized in the row's own slot (block unit amount), so it weighs row_scale today
            if used + float(delta) * (row_scale(scenario, money) if money else 1) > hard_max + 1e-9:
                agent.conn.rollback()
                return {"status": "MONEY_SLOT_CAP", "used_slots": round(used, 4), "delta": float(delta)}
        price = float(_dec(decision["price"]))
        if rail or late:  # the leg tag counts the row's rail steps (prism_core.rail_add.target)
            # No ``session`` key: the AI plan's one-add-per-session count (add_plan.evaluate_plan) skips rail legs.
            extra = {k: meta.get(k) for k in ("rail", "rail_step", "trigger_session", "trigger_price", "trigger_close",
                                          "previous_label") if k in meta or not late}
            extra.update(source="late_add" if late else "rail_add", execute_session=meta.get("session"))
        else:
            extra = {k: meta.get(k) for k in ("scenario_id", "scenario_type", "lens", "plan_hash", "session",
                                              "trigger_price")}
            extra["source"] = "add_plan"
            if meta.get("rail"):  # second add of an ACCELERATION session (reason code on the leg)
                extra.update(rail=meta["rail"], acceleration=meta.get("acceleration"))
        updated, average = apply_add(scenario, delta=delta, price=price, at=now, bar_end=decision["bar_end"],
                                     extra=extra, above_slot=late)
        agent.cursor.execute(_UPDATE_SQL[market], (json.dumps(updated, ensure_ascii=False), row_id))
        agent.conn.commit()
    except Exception:
        agent.conn.rollback()
        raise
    after = float(updated[SCENARIO_KEY]["allocation"])
    # A leader first buy holds this much on top of the plan allocation: the published ticker totals, the
    # one-share floor and the message count it. The add itself is sized on the plan basis (the delta, or the
    # fill to the plan allocation without the extra shares), so it is the same order as on any other row.
    # A late add is such a part too: ``lifted`` is what this add bought above the slot (0 for any other add).
    extra = extra_weight(block)
    lifted = float(extra_weight(updated[SCENARIO_KEY]) - extra)
    # A part sold since (prism_core.partial_sale) is not held: the ticker totals leave it out, so neither the
    # fill to the ticker allocation here nor a subscriber's buys it back.
    held_extra = float(extra - sold_weight(block))
    ticker_fields = ticker_signal_fields(agent, market=market, symbol=campaign["symbol"],
                                         account_key=campaign["account_key"], row_id=row_id,
                                         before=before + held_extra, after=after + held_extra + lifted)
    service = (ExecutionService.domestic if market == "KR" else ExecutionService.us)
    async with service(account_name=account["name"], db_path=agent.db_path) as trading:
        # Fill to the ticker allocation when the broker holding is known; otherwise the delta, as before.
        held = await broker_held_quantity(trading, campaign["symbol"])
        plan_held = held - leader_extra_shares(block) if held else 0
        catch_up = catch_up_cash(
            agent, market=market, symbol=campaign["symbol"], account_key=campaign["account_key"], row_id=row_id,
            block=block, added=delta, held_quantity=held) if held and add_catch_up_enabled(market) else None
        if catch_up is not None:
            cash, cash_basis = catch_up, "catch_up"
        elif not late and plan_held > 0 and "ticker_allocation_after" in ticker_fields:
            cash, cash_basis = fill_to_target_cash(
                block["unit_amount"], _dec(str(ticker_fields["ticker_allocation_after"])) - extra,
                plan_held, price, market), "fill_to_target"
        else:
            cash, cash_basis = scaled_cash(block["unit_amount"], delta, market), "delta"
        if whole_share_quantity(cash, price) <= 0:
            floor_cash = one_share_floor_cash(_dec(block["unit_amount"]) * (1 + extra), held, price, market)
            if floor_cash:
                cash, cash_basis = floor_cash, "one_share_floor"
        intent = OrderIntent.create(
            market=market, account_id=campaign["account_key"], symbol=campaign["symbol"], side="buy",
            order_style="smart", source="micro_split_add",
            source_decision_id=_hash(["micro-split-add", campaign["campaign_id"], decision["bar_end"]]),
            source_position_id=campaign["position_id"], cash_amount=cash, limit_price=price,
            reason="Micro-split add")
        leg_facts = {"decision_id": intent.source_decision_id}  # the post-close fill check finds the leg by it
        if cash_basis in ("fill_to_target", "catch_up", "one_share_floor"):
            leg_facts["order_cash"] = cash
        record_add_leg(agent, market=market, row_id=row_id, bar_end=decision["bar_end"], **leg_facts)
        if whole_share_quantity(cash, price) <= 0:
            result = {"success": False, "status": "blocked_budget", "reason_code": "micro_split_add_below_one_share",
                      "message": "Add budget below one share; strategy allocation recorded", "quantity": 0}
        else:
            kwargs = {"stock_code": campaign["symbol"]} if market == "KR" else {"ticker": campaign["symbol"]}
            result = await trading.execute_buy(buy_amount=cash, limit_price=price, intent=intent,
                                               strict_budget=True, **kwargs)
            if result.get("intent_status") == "FAILED":  # broker rejected: the leg bought nothing
                record_add_leg(agent, market=market, row_id=row_id, bar_end=decision["bar_end"], order_cash=0)
    # One channel message per add: a secondary account's add of the same position sends no second notice.
    announce = campaign["account_key"] == (primary_account_key(agent) or campaign["account_key"])
    if announce:
        agent.message_queue.append(add_message(
            market=market, company_name=row.get("company_name") or campaign["symbol"], ticker=campaign["symbol"],
            before=before + float(extra), after=after + float(extra) + lifted, price=price, average=average,
            order_status=add_order_status(result, market),
            scenario=dict(meta, repeat=str(decision["bar_end"]).endswith(":acceleration")),
            stop_loss=row.get("stop_loss"), now=now))
        agent._msg_types.append("analysis")
        if chat_id:
            await agent.send_telegram_message(chat_id, await_broadcast=True)
        # Subscribers mirror the strategy ledger (sim = broadcast), so the ADD is published once the
        # leg is recorded, whatever the broker did (trade_success says what our own order did).
        try:
            fields = add_signal_fields(market=market, campaign=campaign, meta=meta, before=before,
                                       after=after + lifted, price=price, stop_loss=row.get("stop_loss"), result=result,
                                       signal_id=intent.source_decision_id)
            fields.update(ticker_fields)
            if late:  # bought on top of the slot: a subscriber buys the delta itself, not a fill to one slot
                fields["above_slot"] = True
        except (KeyError, TypeError, ValueError) as error:
            import logging
            logging.getLogger(__name__).warning("[MICRO_SPLIT][%s] add signal skipped: %s", market, error)
            fields = None
        if fields:
            await publish_add_signal(ticker=campaign["symbol"], price=price, fields=fields,
                                     company_name=row.get("company_name") or campaign["symbol"])
    from prism_core.trace_ids import decision_of, trade_trace
    _decision = (campaign.get("plan") or {}).get("source_decision_ref") or decision_of(row.get("scenario"))
    emit_event("micro_split.add_executed", service=f"prism-{market.lower()}-micro-split", market=market,
               ticker=campaign["symbol"], position_id=campaign["position_id"], decision_id=_decision,
               trace_id=trade_trace(market, decision_id=_decision, position_id=campaign["position_id"]),
               attributes={"campaign_id": campaign["campaign_id"], "slot_allocation": after,
                           "scenario_id": meta.get("scenario_id"), "scenario_type": meta.get("scenario_type"),
                           "lens": meta.get("lens"), "plan_hash": meta.get("plan_hash"),
                           "rail": meta.get("rail"), "acceleration": meta.get("acceleration"),
                           "rail_step": meta.get("rail_step"), "trigger_session": meta.get("trigger_session"),
                           "above_slot": lifted, "allocation_before": before,
                           "allocation_after": after, "add_price": price, "average_entry": average,
                           "order_cash": cash, "cash_basis": cash_basis,
                           "broker_held_before": held, "intent_id": intent.id, "broker_success": bool(result.get("success")),
                           "broker_status": result.get("status") or result.get("intent_status"),
                           "broker_quantity": result.get("quantity"),
                           "broker_reason": result.get("reason_code") or result.get("message"),
                           "planned_target": decision.get("target_allocation"), "trigger_price": meta.get("trigger_price"),
                           "session": meta.get("session")})
    return {"status": "EXECUTED", "allocation": after, "cash": cash, "broker": result, "announced": announce}


def allocation_line(scenario, *, profit_rate=None, current_price=None, market="KR", indent="", language=None):
    """Allocation line for partial positions ('' for a full slot), e.g.
    '비중 80% (35%→80%) (1슬롯 기준) / 평균 매수가 10,100원 / 슬롯 기준 손익 +1.58%'.

    With adds, the return is measured from the cost-weighted entry when
    ``current_price`` is given (the row's buy_price stays the initial entry).
    ``market`` picks the currency; ``language`` ("ko"/"en", default by market) the labels.
    """
    if isinstance(scenario, str):
        try:
            scenario = json.loads(scenario or "{}")
        except ValueError:
            scenario = {}
    fraction = slot_fraction(scenario)
    block = record(scenario)
    if fraction >= 1 and block is None:
        return ""
    usd = str(market).upper() == "US"
    us = (language or ("en" if usd else "ko")) == "en"
    label = display(scenario) or f"비중 {round(fraction * 100)}%"
    parts = [label.replace("비중", "Allocation") + " of one slot" if us else label + " (1슬롯 기준)"]
    if block is not None and len(block["legs"]) > 1:
        average = float(average_entry(block))
        price = f"${average:,.2f}" if usd else f"{average:,.0f}원"
        parts.append(f"Average entry {price}" if us else f"평균 매수가 {price}")
        if current_price:
            profit_rate = (float(current_price) / average - 1) * 100
    if profit_rate is not None:
        weighted = profit_rate * fraction
        parts.append(f"Slot-weighted P&L {weighted:+.2f}%" if us else f"슬롯 기준 손익 {weighted:+.2f}%")
    if block is not None and block.get("sold") and not block.get(FOLDED):
        realized = sold_profit(block)
        parts.append(f"Realized on partial sales {realized:+.2f}% of one slot" if us
                     else f"일부 매도 실현 손익 {realized:+.2f}%(슬롯 기준)")
    return indent + " / ".join(parts) + "\n"


def used_slots(scenarios, money=None):
    """Sum of slot allocations over holdings (each legacy row counts as 1).

    ``money`` = the KR account's money slots while KR_ACCOUNT_SLOTS is on: a row bought under another slot
    count is weighed in today's slots (prism_core.account_slots.row_scale). None = no rescaling, as before."""
    if money is None:
        return sum(slot_fraction(s) for s in scenarios)
    from prism_core.account_slots import row_scale
    return sum(slot_fraction(s) * row_scale(s, money) for s in scenarios)


# Bull-regime money-based slots (H-1121, 2026-11-21): for markets in BULL_MONEY_SLOT_MARKETS, while the
# computed regime is bull, the hard cap counts invested weight instead of rows: a new row needs room for
# one full slot (weight + 1 <= MAX_SLOTS) and at most MONEY_SLOT_ROW_CAP rows. Elsewhere unchanged.
MONEY_SLOT_ROW_CAP = 16
_MONEY_SLOT_BULL = {"parabolic", "strong_bull", "moderate_bull"}
_ACCOUNT_SCENARIOS_SQL = {"KR": "SELECT scenario FROM stock_holdings WHERE account_key = ?",
                          "US": "SELECT scenario FROM us_stock_holdings WHERE account_key = ?"}


def money_slot_markets():
    return {m.strip().upper() for m in os.getenv("BULL_MONEY_SLOT_MARKETS", "").split(",") if m.strip()}


def money_slot_mode(market, regime):
    """True while the money-based cap replaces the row cap (flag on for the market and a bull regime)."""
    return (str(market or "").upper() in money_slot_markets()
            and str(regime or "").strip().lower() in _MONEY_SLOT_BULL)


def row_cap(market, regime, hard_max, cap=MONEY_SLOT_ROW_CAP):
    """Row limit shown to the BUY prompt and messages: MONEY_SLOT_ROW_CAP in money mode, else MAX_SLOTS."""
    return cap if money_slot_mode(market, regime) else hard_max


def capacity(market, regime, money, count=None, bull_cap=MONEY_SLOT_ROW_CAP):
    """Display-only account capacity for messages and the dashboard (no gate reads this).

    ``money`` = money slots, ``count`` = row limit outside money mode (None = ``money``), ``bull_cap`` = row
    limit in money mode; a KR account with KR_ACCOUNT_SLOTS on passes its Slots.count and Slots.row_cap.
    ``regime`` is None when unknown (an unrecognised label is kept unknown, not guessed)."""
    from messaging.korean_trading_message import _REGIMES  # labels subscribers already see in trade messages
    count = money if count is None else count
    code = str(regime or "").strip().lower()
    return {"money_slots": money, "max_holdings": row_cap(market, regime, count, bull_cap),
            "max_holdings_base": count, "max_holdings_bull": row_cap(market, "strong_bull", count, bull_cap),
            "regime": code if code in _REGIMES else None, "regime_ko": _REGIMES.get(code)}


def capacity_message(holding_count, used, cap):
    """Portfolio-message lines: names held vs the current limit, money slots used, and why the two differ."""
    now, base, bull, money = cap["max_holdings"], cap["max_holdings_base"], cap["max_holdings_bull"], cap["money_slots"]
    lines = (f"🔸 현재 보유: {holding_count}종목 (현재 최대 {now}종목)\n"
             f"🔸 사용 자금: {used:.1f}/{money}칸\n")
    if base == bull:  # the bull money-slot mode is off for this market: one limit in every regime
        return lines + f"ℹ️ 자금은 {money}칸으로 나눠 운용하며, 최대 보유 종목 수는 {now}종목입니다.\n"
    other = f"(강세장에는 {bull}종목)" if now != bull else f"(평소에는 {base}종목)"
    current = f"현재는 {cap['regime_ko']}이라 최대 {now}종목입니다" if cap["regime_ko"] else f"현재 최대 {now}종목입니다"
    return lines + (f"ℹ️ 자금은 {money}칸으로 나눠 운용하며, 최대 보유 종목 수는 시장 상황에 따라 달라집니다. "
                    f"{current}{other}.\n")


def dashboard_capacity(market, rows, slots=None):
    """Capacity fields for the dashboard JSON. ``rows`` = (date, scenario dict) of holdings and analysed
    candidates; the regime is the newest stamp the buy gate wrote (``_deterministic_market_regime``), with
    its date, because the dashboard job computes no regime of its own. No stamp = regime unknown.
    ``slots`` = prism_core.account_slots.kr_slots() for KR; None = the 10-slot default (US)."""
    from prism_core.account_slots import DEFAULT
    slots = slots or DEFAULT
    stamped = [(str(date or ""), s["_deterministic_market_regime"]) for date, s in rows
               if isinstance(s, dict) and s.get("_deterministic_market_regime")]
    as_of, regime = max(stamped, default=("", None))
    cap = capacity(market, regime, slots.money, slots.count, slots.row_cap)
    cap["regime_as_of"] = as_of[:10] or None
    return cap


def rows_full(rows, hard_max, *, market, regime, scenarios, slots=None):
    """Hard new-entry cap. Below MAX_SLOTS rows nothing changes (each row weighs at most one slot).
    At or above it a new row is allowed only in money mode, under the row cap, with room for one full
    slot. ``scenarios`` is a callable returning the account's holding scenarios; a failed read is full.
    shortcut: reserves a full slot although first legs are 0.3-0.8 slot, pass the planned weight if the
    last partial slot matters.
    ``slots`` (prism_core.account_slots.Slots, KR with KR_ACCOUNT_SLOTS on; ``hard_max`` = its money slots):
    outside money mode the row limit is its count base, in money mode a new row needs ``new_row_room`` money
    slots under its row cap. None = one number for both, as before."""
    count, cap, room = (hard_max, MONEY_SLOT_ROW_CAP, 1) if slots is None else (slots.count, slots.row_cap, slots.new_row_room)
    if rows < min(hard_max, count):
        return False
    if not money_slot_mode(market, regime):
        return rows >= count
    if rows >= cap:
        return True
    try:
        return used_slots(scenarios(), None if slots is None else hard_max) + room > hard_max + 1e-9
    except Exception:  # noqa: BLE001 - unknown usage keeps the row cap
        return True


def ai_cap_reached(holding_scenarios, max_portfolio_size):
    """True when the AI's max_portfolio_size is used up by slot weight, not by row count.

    User decision 2026-10-19: six 35% micro-split rows use about 2.1 slots, so an AI cap of 6 must
    not block a new buy. Legacy rows count as 1 slot. The hard row cap (MAX_SLOTS rows) is a
    separate check that callers keep unchanged.
    """
    return used_slots(holding_scenarios) >= max_portfolio_size


def usage_line(rows, scenarios, hard_max, language="ko", money=None):
    """Portfolio-status line for the BUY prompt: holdings count and slot-weighted usage."""
    used = used_slots(scenarios, money)
    if language == "ko":
        return f"보유 {rows}종목 / 실제 사용 비중 {used:.1f}슬롯 (최대 {hard_max})"
    return f"Holdings {rows} / slot-weighted usage {used:.1f} slots (max {hard_max})"


def keep_fresh_record(cursor, market, row_id, scenario):
    """Before rewriting a holding's scenario from an older snapshot (e.g. the highest_price ratchet),
    carry over the row's current micro_split block so a worker add or plan written meanwhile is not lost,
    and the row's current runner-hold block (prism_core.runner_hold) for the same reason."""
    from prism_core.runner_hold import SCENARIO_KEY as RUNNER_KEY, record as runner_record

    if row_id is None or not isinstance(scenario, dict):
        return scenario
    try:
        row = cursor.execute(_SCENARIO_SQL[str(market).upper()], (row_id,)).fetchone()
        loaded = json.loads(row[0]) if row and row[0] else None
    except (ValueError, TypeError):
        loaded = None
    fresh = record(loaded) if SCENARIO_KEY in scenario else None
    if fresh is not None:
        scenario[SCENARIO_KEY] = fresh
    runner = runner_record(loaded) if isinstance(loaded, dict) else None
    if runner is not None:
        scenario[RUNNER_KEY] = runner
    return scenario


def exit_basis(cursor, market, holding_ids, scenario):
    """(cost-weighted entry, fresh scenario JSON) for a micro-split exit, else None.

    Called by sell_stock inside its BEGIN IMMEDIATE guard: the row is re-read so an
    add committed by the worker after the caller's snapshot is not lost.
    """
    if len(holding_ids) == 1:
        row = cursor.execute(_SCENARIO_SQL[str(market).upper()], (holding_ids[0],)).fetchone()
        if row is not None and row[0]:
            scenario = row[0]
    loaded = json.loads(scenario) if isinstance(scenario, str) else scenario
    block = record(loaded)
    if block is None:
        return None
    if block.get("sold"):  # the closed row stands for the whole position (position_profit_rate)
        loaded = deepcopy(loaded)
        record(loaded)[FOLDED] = True
        return float(average_entry(block)), json.dumps(loaded, ensure_ascii=False)
    text = scenario if isinstance(scenario, str) else json.dumps(scenario, ensure_ascii=False)
    return float(average_entry(block)), text


def dashboard_fields(scenario, *, buy_price=None, current_price=None):
    """Dashboard JSON fields: slot allocation, label, cost-weighted entry, slot-weighted return.

    Legacy rows get allocation 1.0 and no label. ``buy_price`` is the row's
    initial entry (holdings) or the recorded cost-weighted entry (history).
    """
    if isinstance(scenario, str):
        try:
            scenario = json.loads(scenario or "{}")
        except ValueError:
            scenario = {}
    fraction = slot_fraction(scenario)
    block = record(scenario)
    entry = float(average_entry(block)) if block is not None else buy_price
    fields = {"allocation": fraction, "allocation_label": display(scenario) or (
        f"비중 {round(fraction * 100)}%" if fraction < 1 else None), "average_entry": entry,
        "add_count": max(len(block["legs"]) - 1, 0) if block is not None else 0}
    if block is not None and isinstance(block.get("pyramid_row"), dict):
        fields["pyramid_entry_no"] = block["pyramid_row"].get("entry_no")
    sold = (block.get("sold") or []) if block is not None else []
    if current_price and entry:
        # with partial sales: what is (or was last) held at this price plus what the sold parts realized
        weight = float(held(block)[0]) if sold else fraction
        fields["slot_profit_rate"] = (float(current_price) / float(entry) - 1) * 100 * weight + (
            sold_profit(block) if sold else 0)
    if sold:
        fields["partial_sale_count"], fields["partial_sale_profit"] = len(sold), sold_profit(block)
        fields["partial_sales"] = [
            {"at": sale.get("at"), "reason": sale.get("reason"), "allocation": float(sale["allocation"]),
             "price": float(sale["price"]),
             "profit_rate": (float(sale["price"]) / float(sale["entry_price"]) - 1) * 100} for sale in sold]
    return fields


SCORE_POLICY_KEY = "_entry_score_policy"


def score_floor(market):
    """Required buy score for micro-split entries (KR/US); None when not applicable.

    2026-10-02 user decision: a micro-split entry starts at 30-80% of a slot, so it
    enters at score >= 5 in every regime instead of the full-slot regime floors
    (sideways/moderate_bear 8, strong_bear 9). MICRO_SPLIT_MIN_SCORE=off restores them.
    """
    if not live_enabled(market):
        return None
    raw = os.getenv("MICRO_SPLIT_MIN_SCORE", "5").strip().lower()
    if raw in {"", "off", "false", "no", "0"}:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if 1 <= value <= 10 else None


def plan_available(agent, *, market, ticker, current_price, stop_loss):
    """True when a v3-ae plan (hence a fractional order) can be built for this entry."""
    try:
        from observability.b3_ae_capture import build_plan
        build_plan(agent, market=str(market).upper(), ticker=ticker, entry_price=current_price,
                   stop_loss=stop_loss, decision_ref="score-floor-check")
        return True
    except Exception:  # noqa: BLE001 - no plan means the legacy floor stays
        return False


def relaxed_min_score(agent, *, market, ticker, current_price, scenario, min_score, is_add, rebound_pilot,
                      logger=None):
    """(required_score, scenario) for a new entry; relaxes to the micro-split floor only when
    the entry will really be fractional. Adds, pilots and plan-less entries keep min_score."""
    floor = score_floor(market)
    try:
        current = float(min_score or 0)
    except (TypeError, ValueError):
        current = 0.0
    if floor is None or is_add or rebound_pilot or current <= floor:
        return min_score, scenario
    if not plan_available(agent, market=market, ticker=ticker, current_price=current_price,
                          stop_loss=(scenario or {}).get("stop_loss")):
        if logger:
            logger.info("[MICRO_SPLIT_SCORE][%s] %s no plan; legacy floor %s kept", market, ticker, current)
        return min_score, scenario
    updated = dict(scenario or {})
    updated[SCORE_POLICY_KEY] = {"mode": "micro_split_floor", "required_score": floor,
                                 "legacy_required_score": current}
    if logger:
        logger.info("[MICRO_SPLIT_SCORE][%s] %s min_score %s->%s (micro-split entry)", market, ticker, current, floor)
    return floor, updated


def gate_score_override(scenario):
    """Required score the final buy gate must use for a relaxed micro-split entry, or None."""
    policy = (scenario or {}).get(SCORE_POLICY_KEY) if isinstance(scenario, dict) else None
    if isinstance(policy, dict) and policy.get("mode") == "micro_split_floor":
        try:
            return float(policy["required_score"])
        except (KeyError, TypeError, ValueError):
            return None
    return None


def buy_prompt_block(market, language="ko"):
    """Per-report BUY guidance while micro-split LIVE is on; '' otherwise (byte-identical prompts)."""
    floor = score_floor(market)
    if floor is None:
        return ""
    value = int(floor) if float(floor).is_integer() else floor
    # Framing first, then the rule. A micro-split pilot changes the error costs, so this block
    # states which shared lines it supersedes instead of leaving the model to reconcile them.
    # 2026-10-19: a missed entry is re-caught only by the re-entry rule (prism_core/reentry_v3_live.py,
    # observability/reentry_shadow.py STOP_EXIT / LOCATION_SKIP / ENTER_BLOCKED), not "never again".
    if language == "ko":
        return (
            "\n\n### 초분할 진입 프레임 (이번 신규 진입에 우선 적용)\n"
            "이번 매수는 1슬롯의 30~80%만 먼저 사는 정찰병 진입입니다. 비중은 시스템이 변동성(ATR)으로 이미 줄여 두었고, "
            "맞으면 증액 시나리오(add_plan)로 키우며, 틀리면 최초 진입가 기준 손절로 작게 끝납니다(예: 비중 35% × 손절 6% = "
            "슬롯의 약 2%). 그래서 이 판단의 오류 비용은 비대칭입니다. 틀린 진입은 작게 잘리지만, 놓친 진입은 재진입 "
            "규칙이 신호를 낼 때에만 다시 잡히고 그때는 대개 더 높은 가격입니다.\n"
            "- 불확실성은 미진입이 아니라 비중이 처리합니다. 아래 기준을 모두 통과했다면 '확신 부족'·'추가 확인 필요'·"
            "'돌파 확인 후'는 미진입 사유가 아닙니다. 확인되면 더 사는 일은 add_plan 시나리오(breakout·pullback_reclaim 등)의 "
            "몫이니 그 조건은 시나리오로 쓰십시오.\n"
            "- 점수는 산정 기준대로 매기십시오. 입력에 기준을 충족하는 근거가 있는데 '애매하다'는 이유로 한 단계 낮추지 "
            "마십시오. 근거가 없으면 만들어내지 마십시오.\n"
            "- 바뀌지 않는 것: 1단계 펀더멘털·1.5단계 추세·1.6단계 상습 손절 게이트, 미진입 단독·복합 사유, "
            "손익비 floor, 최대 손절폭, 손절 규칙. "
            "목표 산정만 아래 규칙을 따르며, 이 규칙은 모든 국면에 적용됩니다. 이 프레임은 기준 안의 재량 판단에만 적용됩니다.\n"
            "- 이번 매수는 초분할(최초 비중 + 증액 시나리오)이고 매도는 기존대로 전량입니다(시스템 제약 4). 제약 2·3은 "
            "진입/미진입 결정 문장에만 적용되며 add_plan의 조건부 시나리오를 막지 않습니다.\n"
            f"\n### 초분할 진입 기준 (결정론적)\n"
            f"진입 최소 점수는 시장 국면과 관계없이 {value}점입니다(매트릭스의 min_score 열과 JSON 예시값 대신). min_score "
            f"필드에 {value}점을 쓰십시오. 결정 규칙: effective_score ≥ {value} AND 1·1.5·1.6단계 게이트 통과 AND 미진입 "
            "단독·복합 사유 없음 AND 손익비 ≥ 현재 국면 floor AND |손절폭| ≤ 최대 손절폭 AND 모멘텀 신호·추가 확인 개수 "
            "충족 → 진입. min_score 외의 매트릭스 값, 점수 산정 기준, 스키마는 바뀌지 않습니다.\n"
            f"- 이번 진입에 초분할 계획(최초 비중·증액 시나리오)을 만들 수 없으면 시스템은 {value}점 대신 국면별 기존 하한을 "
            "적용합니다(횡보·moderate_bear 8점, strong_bear 9점, 횡보이면서 시장 흐름 지표가 상승 추세(UPTREND)이면 7점; "
            "지시문의 분산일 강등·반등 시험매수 예외 포함). "
            f"min_score 필드에는 그대로 {value}점을 쓰십시오.\n"
            "- 목표 도달은 어떤 국면에서도 매도가 아니라 trailing 전환이고(2026-10-07 매도 원칙), 초분할에서는 바로 위 저항 돌파가 증액 조건입니다. 그래서 가장 가까운 확정 주요 저항이 "
            "현재가 +3% 이내이면 그 저항은 목표가 아니라 증액 조건입니다. add_plan에 그 저항 돌파(breakout) 시나리오를 "
            "쓰고, target_price는 그 다음 확정 주요 저항까지 거리의 80%로 산정합니다. 다음 저항이 없으면 2a 조건을 확인하고, "
            "둘 다 없으면 기존대로 목표 근거 없음입니다. 이는 손익비를 맞추려는 선택이 아니라 이 규칙에서 나온 목표이므로 "
            "'먼 저항 금지' 계약의 예외이며, target_provenance.reason에 첫 저항 가격과 '증액 조건'을 쓰십시오. 이 규칙은 "
            "횡보·약세 국면에도 같이 적용합니다.\n")
    return (
        "\n\n### Micro-split entry frame (takes precedence for this new entry)\n"
        "This buy is a scout entry: only 30-80% of one slot is bought first. The system has already sized it down by "
        "volatility (ATR); if it works, the add scenarios (add_plan) build it up, and if it fails, the initial-entry "
        "stop ends it small (e.g. 35% allocation x 6% stop = about 2% of a slot). The error costs are therefore "
        "asymmetric: a wrong entry is cut small, while a missed entry is re-caught only when the re-entry rule "
        "fires, usually at a higher price.\n"
        "- Size, not abstention, absorbs uncertainty. When every criterion below passes, 'low conviction', 'needs "
        "more confirmation' or 'wait for the breakout' is not a no-entry reason; buying more on confirmation is the "
        "job of the add_plan scenarios (breakout, pullback_reclaim, ...), so write that condition as a scenario.\n"
        "- Score by the rubric. When the inputs contain evidence that meets a band, do not mark it down a step for "
        "being 'borderline'. Never invent evidence that is not there.\n"
        "- Unchanged: the Step 1 fundamental, Step 1.5 trend and Step 1.6 repeat stop-out gates, standalone and "
        "compound no-entry reasons, the R/R floor, the maximum stop width and the stop "
        "rules. Only the target follows the "
        "rule below, and that rule applies in every regime. This frame only applies to discretionary judgment inside those criteria.\n"
        "- This buy is a micro-split (initial allocation plus add scenarios) and selling stays a full exit "
        "(system constraint 4). Constraints 2 and 3 apply to the enter/no-entry decision only and do not forbid "
        "conditional add_plan scenarios.\n"
        "\n### Micro-split entry threshold (deterministic)\n"
        f"The minimum entry score is {value} in every market regime (instead of the matrix min_score column and the "
        f"JSON example values). Write {value} in "
        f"min_score. Decision rule: effective_score >= {value} AND Steps 1, "
        "1.5 and 1.6 pass AND no standalone or compound no-entry reason AND R/R >= the current regime floor AND "
        "|stop| <= the maximum stop AND the momentum-signal and extra-confirmation counts are met -> Enter. Every "
        "other matrix value, the scoring rubric and the schema are unchanged.\n"
        "- If a micro-split plan (initial allocation plus add scenarios) cannot be built for this entry, the system "
        f"applies the regime's existing floor instead of {value} (sideways and moderate_bear 8, strong_bear 9, "
        f"sideways with an UPTREND market pulse 7, with the instruction's distribution step-down and rebound-pilot "
        f"exceptions). Still write {value} in min_score.\n"
        "- In every regime reaching the target switches to a trailing stop instead of selling (2026-10-07 sell "
        "policy), and in a micro-split a break above the next "
        "resistance is an add condition. So when the nearest confirmed major resistance is within +3% of the current "
        "price, that resistance is an add condition, not the target: write a breakout add_plan scenario over it and "
        "set target_price at 80% of the distance to the following confirmed major resistance. If there is none, "
        "check the 2a conditions; if neither applies, the target is unsupported as before. This target comes from "
        "this rule, not from fitting the R/R floor, so it is an exception to the no-farther-resistance contract; "
        "state the first resistance price and 'add condition' in target_provenance.reason. This rule applies in "
        "sideways and bear regimes too.\n")


def journal_position_line(scenario, profit_rate=None):
    """Journal/compression line on position size for partial positions; '' for a full slot.

    The retrospective must know a stop on 35% of a slot is not a full-slot loss and that
    adds changed the average entry (lessons and compressed intuitions inherit this)."""
    if isinstance(scenario, str):
        try:
            scenario = json.loads(scenario or "{}")
        except ValueError:
            scenario = {}
    fraction = slot_fraction(scenario)
    block = record(scenario)
    if fraction >= 1 and block is None:
        return ""
    parts = [f"{fraction:.0%} of one slot"]
    if block is not None:
        legs = block.get("legs") or []
        first = float(legs[0]["allocation"]) + float(leg_extra(legs[0])) if legs else fraction
        adds = max(len(legs) - 1, 0)
        tilt = block.get("conviction_tilt") or {}
        tilted = f" (top-setup tilt from {float(tilt['base']):.0%})" if tilt.get("base") else ""
        half = block.get("first_half_size") or {}
        tilted += f" (first-buy half of {float(half['base']):.0%})" if half.get("base") else ""
        bear = block.get("long_bear_first_buy") or {}
        if bear.get("sized"):
            tilted += f" (long-bear first buy x{float(bear['factor']):g} of {float(bear['base']):.0%})"
        lead = block.get("leader_first_buy") or {}
        if lead.get("extra"):
            tilted += f" (leader first buy x{float(lead['factor']):g} of {float(lead['base']):.0%})"
        parts.append(f"initial {first:.0%}{tilted}, {adds} add(s)")
        if adds:
            parts.append(f"cost-weighted entry {float(average_entry(block)):,.2f}")
    if profit_rate is not None:
        parts.append(f"slot-weighted return {profit_rate * fraction:+.2f}%")
    return "- Position Size (micro-split): " + "; ".join(parts) + "\n"


def journal_stock_data(stock_data, *, buy_price, scenario, stop_changes=None):
    """stock_data for the journal with the recorded (cost-weighted) entry, fresh scenario and the trade's
    stop history (prism_core.journal_facts.stop_changes)."""
    data = dict(stock_data or {})
    data["buy_price"] = buy_price
    data["scenario"] = scenario
    data["stop_changes"] = stop_changes
    return data
