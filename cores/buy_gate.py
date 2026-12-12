"""Deterministic new-entry gate shared by the KR and US simulators.

The LLM still supplies the thesis and qualitative judgement.  This module is
the final, market-independent underwriting check for a *new* entry.  It never
places orders and it never changes an existing position or a sell decision.

The gate deliberately validates fields that are available in both current and
legacy scenario records.  Optional newer fields (fundamental/momentum counts)
are checked when present, while missing legacy fields do not make historical
scenarios impossible to replay.
"""

from __future__ import annotations

import math
import os
import re
from typing import Any, Mapping

from prism_core.entry_score_policy import evaluate_entry_score_policy


REGIME_RULES: dict[str, dict[str, float | int]] = {
    "parabolic": {"min_score": 4, "rr_floor": 0.7, "max_loss_pct": 7.0, "min_momentum": 1, "min_confirmation": 0},
    "strong_bull": {"min_score": 4, "rr_floor": 1.0, "max_loss_pct": 7.0, "min_momentum": 1, "min_confirmation": 0},
    "moderate_bull": {"min_score": 4, "rr_floor": 1.2, "max_loss_pct": 7.0, "min_momentum": 1, "min_confirmation": 0},
    "sideways": {"min_score": 5, "rr_floor": 1.3, "max_loss_pct": 6.0, "min_momentum": 1, "min_confirmation": 0},
    "moderate_bear": {"min_score": 5, "rr_floor": 1.5, "max_loss_pct": 5.0, "min_momentum": 2, "min_confirmation": 1},
    "strong_bear": {"min_score": 6, "rr_floor": 1.8, "max_loss_pct": 5.0, "min_momentum": 2, "min_confirmation": 1},
}

_REGIME_RE = re.compile(
    r"\b(parabolic|strong_bull|moderate_bull|sideways|moderate_bear|strong_bear)\b",
    re.IGNORECASE,
)
_T1_RE = re.compile(r"T1_hit[^:]*:\s*(true|false)", re.IGNORECASE)
_T2_RE = re.compile(r"T2_hit[^:]*:\s*(true|false)", re.IGNORECASE)
_DIST_RE = re.compile(r"distribution\s*days[^:]*:\s*(\d+)", re.IGNORECASE)
# KR/US facts use signed decimal percentages. Keep legacy unitless decimals,
# but require a complete value, not a prefix of malformed text or another unit.
_VOLATILITY_VALUE = (
    r"(\+?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+))"
    r"(?:[ \t]*%(?=$|[\s/;|,)])|"
    r"(?=[ \t]*(?:$|[\r\n/;|)]|,(?![0-9])|(?:ATR20|ADR20)\b)))"
)
_ATR_RE = re.compile(r"\bATR20\s*[:=]\s*" + _VOLATILITY_VALUE, re.IGNORECASE)
_ADR_RE = re.compile(r"\bADR20\s*[:=]\s*" + _VOLATILITY_VALUE, re.IGNORECASE)

# "- 52주 확정 최고가(당일 봉 제외, 확정 250거래일): 1,234.56 | ..." (prism_core.breakout_facts)
_HIGH52_RE = re.compile(r"52주 확정 최고가\([^)]*\):\s*([0-9][0-9,]*(?:\.[0-9]+)?)")
# Outside a bull regime, a regular new buy more than 25% below its confirmed 52-week high is refused
# (user-approved LIVE 2026-11-21, H-1121-nonbull-52w). Rollback = empty NONBULL_52W_GATE_MARKETS.
NONBULL_52W_MIN_RATIO = 0.75
_BULL_REGIMES = {"parabolic", "strong_bull", "moderate_bull"}

_DISTRIBUTION_CAUTION = 6
_REGIME_STEP_DOWN = {
    "parabolic": "strong_bull",
    "strong_bull": "moderate_bull",
    "moderate_bull": "sideways",
    "sideways": "moderate_bear",
    "moderate_bear": "strong_bear",
    "strong_bear": "strong_bear",
}
def _number(value: Any) -> float | None:
    try:
        if value is None or isinstance(value, bool):
            return None
        return float(str(value).replace(",", "").replace("%", "").replace("$", "").strip())
    except (TypeError, ValueError):
        return None


def normalize_regime(value: Any) -> str | None:
    match = _REGIME_RE.search(str(value or ""))
    return match.group(1).lower() if match else None


def _bool_value(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        raw = value.strip().lower()
        if raw in {"true", "pass", "passed", "통과", "yes", "1"}:
            return True
        if raw in {"false", "fail", "failed", "미달", "no", "0"}:
            return False
    return None


def _finding(code: str, message: str, *, hard: bool = True) -> dict[str, Any]:
    return {"code": code, "message": message, "hard": hard}


def _distribution_from_text(text: str) -> int | None:
    match = _DIST_RE.search(text or "")
    return int(match.group(1)) if match else None


def _volatility_from_text(text: str) -> tuple[float | None, float | None]:
    atr = _ATR_RE.search(text or "")
    adr = _ADR_RE.search(text or "")

    def finite_value(match: re.Match | None) -> float | None:
        value = _number(match.group(1)) if match else None
        return value if value is not None and math.isfinite(value) else None

    return (
        finite_value(atr),
        finite_value(adr),
    )


def nonbull_52w_gate_markets() -> set[str]:
    return {m.strip().upper() for m in os.getenv("NONBULL_52W_GATE_MARKETS", "").split(",") if m.strip()}


def sideways_from_bull_markets() -> set[str]:
    # User-approved LIVE 2026-12-03. Rollback = empty BUY_GATE_SIDEWAYS_FROM_BULL_MARKETS.
    return {m.strip().upper() for m in os.getenv("BUY_GATE_SIDEWAYS_FROM_BULL_MARKETS", "KR,US").split(",") if m.strip()}


def narrow_bull_markets() -> set[str]:
    # User-approved LIVE 2026-12-06. Rollback = empty BUY_GATE_NARROW_BULL_MARKETS.
    return {m.strip().upper() for m in os.getenv("BUY_GATE_NARROW_BULL_MARKETS", "KR").split(",") if m.strip()}


def extended_bull_markets() -> set[str]:
    # User-approved LIVE 2026-12-06. Rollback = empty BUY_GATE_EXTENDED_BULL_MARKETS.
    return {m.strip().upper() for m in os.getenv("BUY_GATE_EXTENDED_BULL_MARKETS", "US").split(",") if m.strip()}


def bear_rally_markets() -> set[str]:
    # User-approved LIVE 2026-12-09. Rollback = empty BUY_GATE_BEAR_RALLY_MARKETS.
    return {m.strip().upper() for m in os.getenv("BUY_GATE_BEAR_RALLY_MARKETS", "US").split(",") if m.strip()}


def sustained_bear_markets() -> set[str]:
    # User-approved LIVE 2026-12-12. Rollback = empty BUY_GATE_SUSTAINED_BEAR_MARKETS.
    return {m.strip().upper() for m in os.getenv("BUY_GATE_SUSTAINED_BEAR_MARKETS", "US").split(",") if m.strip()}


def effective_buy_regime(regime: Any, distribution_days: int | None) -> tuple[str | None, bool]:
    """Return the computed regime after the deterministic distribution caution."""
    base = normalize_regime(regime)
    if base is None:
        return None, False
    caution = distribution_days is not None and distribution_days >= _DISTRIBUTION_CAUTION
    return (_REGIME_STEP_DOWN[base] if caution else base), caution


def evaluate_production_buy_gate(
    scenario: Mapping[str, Any] | None,
    *,
    current_price: float | None,
    market_regime: Any,
    score_override: float | None = None,
    trend_facts: str = "",
    distribution_days: int | None = None,
    is_add: bool = False,
    market_pulse: str | None = None,
    pilot_budget_available: bool = False,
    required_score_override: float | None = None,
    score_exempt: bool = False,
    t1_exempt: bool = False,
    market: str | None = None,
    sideways_from_bull: bool | None = None,
    narrow_bull: bool | None = None,
    market_breadth: float | None = None,
    extended_bull: bool | None = None,
    index_return_120d: float | None = None,
    index_vs_ma200: float | None = None,
    bear_rally: bool | None = None,
    index_ma200_change_20: float | None = None,
    sustained_bear: bool | None = None,
) -> dict[str, Any]:
    """Evaluate one candidate immediately before the simulator buy call.

    ``required_score_override`` replaces the regime score floor for a verified
    micro-split entry (KR/US, 2026-10-02); every other gate is unchanged.

    ``score_exempt`` skips the score floor for a new entry that has no AI score
    (rule-approved re-entry, 2026-10-10); every other gate is unchanged.

    ``t1_exempt`` turns the T1 trend gate (close below the 50-day line) into a
    recorded, non-blocking finding for a rule-approved re-entry (user decision
    2026-10-10); T2 and every other gate are unchanged.

    ``market`` ("KR"/"US") enables the non-bull 52-week gate when listed in
    NONBULL_52W_GATE_MARKETS: a regular new buy (not an add, not a rule-approved
    re-entry) is refused while the computed regime is not bullish and the price
    is below 75% of the confirmed 52-week high in the trend facts. An unknown
    high stays unknown and does not block.

    ``sideways_from_bull`` (prism_core.sideways_from_bull) is True when the previous completed
    session was sideways in a run that began right after a bull session. With ``market`` listed in
    BUY_GATE_SIDEWAYS_FROM_BULL_MARKETS it refuses a regular new buy (not an add, not a rule-approved
    re-entry). None is unknown: recorded in the result as None, never a block.

    ``narrow_bull`` / ``extended_bull`` (prism_core.deceptive_bull) are True when the previous completed
    session was a bull label with low ``market_breadth`` / with ``index_return_120d`` already high. With
    ``market`` listed in BUY_GATE_NARROW_BULL_MARKETS / BUY_GATE_EXTENDED_BULL_MARKETS they refuse the
    same regular new buy as ``sideways_from_bull``. The flags and the two measured values are recorded
    as given; None is unknown and never a block.

    ``bear_rally`` (prism_core.deceptive_bull) is True when the previous completed session was a bull
    label while the index 200-session average (``index_ma200_change_20`` = its change over 20 sessions)
    was falling. With ``market`` listed in BUY_GATE_BEAR_RALLY_MARKETS it refuses the same regular new
    buy; recorded the same way, None never blocks.

    ``market_regime`` must be the programmatically computed regime.  A missing
    regime is a hard stop for a new buy: a data outage may reduce opportunity,
    but must not silently remove the market-risk filter.

    ``market_pulse`` and ``pilot_budget_available`` are runtime-authoritative
    inputs. Never derive them solely from LLM scenario policy annotations.
    ``pilot_budget_available`` retains its historical API name, but now means
    the runtime can record a NEW half-slot strategy entry, not that an account
    has cash. Broker caps are separately enforced before physical submission.
    """
    data = dict(scenario or {})
    facts = trend_facts or str(data.get("_deterministic_trend_facts") or "")
    if distribution_days is None:
        distribution_days = _distribution_from_text(facts)
    atr20_pct, adr20_pct = _volatility_from_text(facts)

    findings: list[dict[str, Any]] = []
    computed_regime = normalize_regime(market_regime)
    scenario_regime = normalize_regime(data.get("market_condition"))
    effective_regime, distribution_caution = effective_buy_regime(computed_regime, distribution_days)

    if computed_regime is None:
        findings.append(_finding("missing_computed_regime", "programmatic market regime unavailable"))
    rule = REGIME_RULES.get(effective_regime or "")
    if rule is None:
        findings.append(_finding("missing_regime_rule", "no deterministic rule is available for the market regime"))

    score = _number(score_override)
    if score is None:
        score = _number(data.get("effective_score"))
    if score is None:
        buy_score = _number(data.get("buy_score"))
        macro = _number(data.get("macro_adjustment")) or 0.0
        score = (buy_score + macro) if buy_score is not None else None
    score_policy = None
    if score_exempt and not is_add:
        score_policy = {"mode": "score_exempt", "reason": "rule-approved re-entry (no AI score)"}
    elif score is None:
        findings.append(_finding("missing_score", "effective buy score is unavailable"))
    elif rule is not None:
        scenario_min = _number(data.get("min_score")) or 0.0
        score_policy = evaluate_entry_score_policy(
            score, data.get("min_score"), computed_regime, market_pulse,
            data.get("decision"), effective_regime=effective_regime,
            distribution_caution=distribution_caution,
            pilot_budget_available=pilot_budget_available, is_add=is_add,
            rule_min_score=float(rule["min_score"]),
        )
        required_score = max(scenario_min, score_policy["required_score"])
        override = _number(required_score_override)
        if override is not None and not is_add:
            required_score = override
            score_policy = {**score_policy, "required_score": override, "micro_split_floor": True}
        if score < required_score:
            findings.append(_finding(
                "score_below_floor",
                f"effective score {score:g} < required {required_score:g} ({effective_regime})",
            ))

    fundamental = data.get("fundamental_check")
    fundamental_passed = _bool_value(fundamental.get("all_passed")) if isinstance(fundamental, Mapping) else None
    if fundamental_passed is False and effective_regime in {"sideways", "moderate_bear", "strong_bear"}:
        findings.append(_finding("fundamental_gate_failed", "fundamental_check.all_passed=false in a cautious regime"))

    momentum = _number(data.get("momentum_signal_count"))
    confirmation = _number(data.get("additional_confirmation_count"))
    if rule is not None and momentum is not None and momentum < float(rule["min_momentum"]):
        findings.append(_finding("momentum_count_below_floor", f"momentum signals {momentum:g} < {rule['min_momentum']}"))
    if rule is not None and confirmation is not None and confirmation < float(rule["min_confirmation"]):
        findings.append(_finding("confirmation_count_below_floor", f"confirmations {confirmation:g} < {rule['min_confirmation']}"))

    price = _number(current_price)
    target = _number(data.get("target_price"))
    stop = _number(data.get("stop_loss"))
    recomputed_rr = None
    volatility_shadow: dict[str, Any] | None = None
    if price is None or price <= 0:
        findings.append(_finding("invalid_current_price", "current price is unavailable or non-positive"))
    else:
        if target is None or target <= 0:
            findings.append(_finding("missing_target", "target_price is unavailable"))
        elif target <= price:
            findings.append(_finding("invalid_target", "target_price must be above current price"))
        if stop is None or stop <= 0:
            findings.append(_finding("missing_stop", "stop_loss is unavailable"))
        elif stop >= price:
            findings.append(_finding("invalid_stop", "stop_loss must be below current price"))

        expected_return = ((target - price) / price * 100.0) if target is not None and target > price else None
        expected_loss = ((price - stop) / price * 100.0) if stop is not None and 0 < stop < price else None
        if expected_loss is not None:
            volatility_values = [v for v in (atr20_pct, adr20_pct) if v is not None and v > 0]
            try:
                from cores.shadow_lifecycle import feature_mode
                volatility_mode = feature_mode("atr_stop_width")
            except Exception:
                volatility_mode = "shadow"
            if volatility_values and volatility_mode != "off":
                noise_floor = max(volatility_values) * 0.5
                if expected_loss < noise_floor:
                    volatility_shadow = {
                        "code": "stop_below_volatility_noise_floor",
                        "message": (
                            f"stop width {expected_loss:.2f}% < 0.5×max(ATR20/ADR20) "
                            f"{noise_floor:.2f}% (ATR20={atr20_pct}, ADR20={adr20_pct})"
                        ),
                        "hard": volatility_mode == "live",
                    }
                    findings.append(volatility_shadow)
        if expected_return is not None and expected_loss and expected_loss > 0:
            recomputed_rr = expected_return / expected_loss
            if rule is not None and recomputed_rr < float(rule["rr_floor"]):
                findings.append(_finding("rr_below_floor", f"recomputed R/R {recomputed_rr:.2f} < {rule['rr_floor']:.2f}"))
            if rule is not None and expected_loss > float(rule["max_loss_pct"]) + 0.25:
                findings.append(_finding("stop_exceeds_regime_limit", f"loss width {expected_loss:.2f}% > {rule['max_loss_pct']:.2f}%"))

            # Arithmetic consistency is checked at the price the scenario was written
            # for: its reported entry_price (kept as _analysis_entry_price once the
            # scenario contract refreshes entry_price). Quote drift since then is
            # judged by the floors above at the fresh price, not misreported as
            # fabricated arithmetic.
            basis = next((value for value in (_number(data.get("_analysis_entry_price")),
                                              _number(data.get("entry_price")))
                          if value is not None and stop < value < target), price)
            basis_return = (target - basis) / basis * 100.0
            basis_loss = (basis - stop) / basis * 100.0
            basis_rr = basis_return / basis_loss
            reported_rr = _number(data.get("risk_reward_ratio"))
            if reported_rr is not None:
                tolerance = max(0.15, abs(basis_rr) * 0.10)
                if abs(reported_rr - basis_rr) > tolerance:
                    # Recorded, not blocking (user decision 2026-10-10): the floors above already use
                    # the recomputed R/R, so the AI's arithmetic slip alone must not refuse the entry.
                    findings.append(_finding("rr_arithmetic_mismatch", f"reported R/R {reported_rr:.2f} != {basis_rr:.2f}",
                                             hard=False))

            for field, expected in (("expected_return_pct", basis_return), ("expected_loss_pct", basis_loss)):
                reported = _number(data.get(field))
                if reported is not None and abs(reported - expected) > max(0.25, abs(expected) * 0.10):
                    findings.append(_finding("risk_arithmetic_mismatch", f"{field} {reported:.2f} != {expected:.2f}",
                                             hard=False))

    t1 = _T1_RE.search(facts)
    t2 = _T2_RE.search(facts)
    if t1 and t1.group(1).lower() == "true":
        if t1_exempt and not is_add:
            findings.append(_finding("individual_trend_t1_exempt",
                                     "T1 hit; not blocking for a rule-approved re-entry", hard=False))
        else:
            findings.append(_finding("individual_trend_t1", "T1 individual trend gate is hit"))
    if t2 and t2.group(1).lower() == "true":
        findings.append(_finding("individual_trend_t2", "T2 individual trend gate is hit"))

    high52_ratio = None
    high52 = _HIGH52_RE.search(facts)
    high52_value = _number(high52.group(1)) if high52 else None
    if high52_value and price is not None and price > 0:
        high52_ratio = price / max(high52_value, price)
        if (not is_add and not score_exempt and computed_regime is not None
                and computed_regime not in _BULL_REGIMES and high52_ratio < NONBULL_52W_MIN_RATIO
                and str(market or "").upper() in nonbull_52w_gate_markets()):
            findings.append(_finding(
                "nonbull_far_below_52w_high",
                f"price is {high52_ratio * 100:.1f}% of the 52-week high (< {NONBULL_52W_MIN_RATIO * 100:.0f}%) in {computed_regime}",
            ))

    if (sideways_from_bull is True and not is_add and not score_exempt
            and str(market or "").upper() in sideways_from_bull_markets()):
        findings.append(_finding(
            "sideways_from_bull_first_buy",
            "previous session is sideways in a run that began right after a bull session",
        ))

    if (narrow_bull is True and not is_add and not score_exempt
            and str(market or "").upper() in narrow_bull_markets()):
        findings.append(_finding(
            "narrow_bull_first_buy",
            f"previous session is a bull label with market breadth {market_breadth} below the limit",
        ))

    if (extended_bull is True and not is_add and not score_exempt
            and str(market or "").upper() in extended_bull_markets()):
        findings.append(_finding(
            "extended_bull_first_buy",
            f"previous session is a bull label with the index already extended "
            f"(vs 200-session average {index_vs_ma200}, 120-session return {index_return_120d})",
        ))

    if (bear_rally is True and not is_add and not score_exempt
            and str(market or "").upper() in bear_rally_markets()):
        findings.append(_finding(
            "bear_rally_first_buy",
            f"previous session is a bull label while the index 200-session average is falling ({index_ma200_change_20})",
        ))

    # Unlike the first-buy pauses above this one also rests re-entry buys (no score_exempt carve-out).
    if sustained_bear is True and not is_add and str(market or "").upper() in sustained_bear_markets():
        findings.append(_finding(
            "sustained_bear_buy",
            "index below its falling 200-session average for 40 sessions with a 252-session low in the last 40",
        ))

    if distribution_caution:
        findings.append(_finding(
            "distribution_day_caution",
            f"distribution days={distribution_days}; effective regime {computed_regime}->{effective_regime}",
            hard=False,
        ))

    hard_findings = [item for item in findings if item["hard"]]
    shadow_findings = [item for item in findings if not item["hard"]]
    return {
        "allowed": not hard_findings,
        "would_block": bool(hard_findings),
        "is_add": bool(is_add),
        "computed_regime": computed_regime,
        "scenario_regime": scenario_regime,
        "effective_regime": effective_regime,
        "distribution_days": distribution_days,
        "distribution_caution": distribution_caution,
        "score_policy": score_policy,
        "recomputed_rr": recomputed_rr,
        "high52_ratio": high52_ratio,
        "sideways_from_bull": sideways_from_bull,
        "narrow_bull": narrow_bull,
        "market_breadth": market_breadth,
        "extended_bull": extended_bull,
        "index_return_120d": index_return_120d,
        "index_vs_ma200": index_vs_ma200,
        "bear_rally": bear_rally,
        "index_ma200_change_20": index_ma200_change_20,
        "sustained_bear": sustained_bear,
        "findings": findings,
        "hard_findings": hard_findings,
        "shadow_findings": shadow_findings,
        "atr20_pct": atr20_pct,
        "adr20_pct": adr20_pct,
        "volatility_noise_floor_pct": (
            max(v for v in (atr20_pct, adr20_pct) if v is not None and v > 0) * 0.5
            if any(v is not None and v > 0 for v in (atr20_pct, adr20_pct))
            else None
        ),
        "reason": "; ".join(item["message"] for item in hard_findings),
    }


__all__ = [
    "REGIME_RULES",
    "effective_buy_regime",
    "evaluate_production_buy_gate",
    "normalize_regime",
]
