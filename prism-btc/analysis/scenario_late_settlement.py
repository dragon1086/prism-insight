"""Read-only replay of delayed financial evidence. Never clears a live fence.

Use a separate SQLite file for this journal, never the trading database.
Input is the verified accounting observation at the time of the flat check.
"""
import json
from decimal import Decimal

from live.scenario_accounting import reconcile_scenario


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _flat(snapshot):
    return (snapshot["exchange_flat"] is True and snapshot["open_orders"] == []
            and snapshot["position"]["symbol"] == "BTCUSDT"
            and snapshot["position"]["positionIdx"] == 0
            and Decimal(str(snapshot["position"]["size"])) == 0)


def observe(conn, scenario, *, evidence, orders, snapshot, schedule):
    """Append one verified observation; return a settlement only on its first insertion."""
    _require(not conn.in_transaction, "dedicated journal required")
    _require(not conn.execute("SELECT 1 FROM sqlite_master WHERE name LIKE 'llm_scenario_%'").fetchone(),
             "trading database refused")
    _require(isinstance(scenario, str) and scenario, "missing scenario")
    _require(_flat(snapshot), "not verified flat")
    _require(evidence["response_pages_complete"] is True and not evidence.get("unmatched_ids"),
             "incomplete financial pages")
    current = {o["order_id"]: o for o in orders}
    _require(len(current) == len(orders) and current, "ambiguous orders")
    result = reconcile_scenario(scenario, evidence, orders, snapshot, funding_schedule=schedule)
    payload = json.dumps(dict(evidence=evidence, orders=orders, snapshot=snapshot, schedule=schedule),
                         sort_keys=True, allow_nan=False)
    with conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS observations(
            scenario TEXT NOT NULL, end_ms INTEGER NOT NULL, payload TEXT NOT NULL,
            settlement TEXT, PRIMARY KEY(scenario, end_ms))""")
        conn.execute("""CREATE TABLE IF NOT EXISTS execution_owners(
            execution TEXT PRIMARY KEY, scenario TEXT NOT NULL)""")
        conn.execute("BEGIN IMMEDIATE")
        previous = conn.execute(
            "SELECT end_ms,payload,settlement FROM observations WHERE scenario=? ORDER BY end_ms DESC LIMIT 1",
            (scenario,)).fetchone()
        settlement = result["settlement"]
        if previous:
            end, raw, completed = previous
            if raw == payload:
                return "duplicate", None
            _require(evidence["end_ms"] > end, "stale observation")
            prior = json.loads(raw)
            before = prior["evidence"]
            _require(before["start_ms"] == evidence["start_ms"], "changed start")
            _require(len(prior["orders"]) == len(current), "changed order set")
            for order in prior["orders"]:
                new = current.get(order["order_id"])
                _require(new and new["side"] == order["side"] and new["role"] == order["role"]
                         and (new == order if order["terminal"] else
                              Decimal(str(new["cumulative_qty"])) >= Decimal(str(order["cumulative_qty"]))),
                         "changed order")
            for key in ("trades", "funding"):
                _require(all(v in evidence[key] for v in before[key]), "changed financial evidence")
            if completed:
                _require(json.loads(completed) == settlement, "settlement conflict")
                return "duplicate", None
        for trade in evidence["trades"]:
            execution = trade["execution_id"]
            conn.execute("INSERT OR IGNORE INTO execution_owners VALUES(?,?)", (execution, scenario))
            owner = conn.execute("SELECT scenario FROM execution_owners WHERE execution=?",
                                 (execution,)).fetchone()
            _require(owner and owner[0] == scenario, "execution reused")
        if settlement:
            _require(settlement["execution_ids"] and evidence["end_ms"] >= evidence["start_ms"],
                     "missing fills")
        conn.execute("INSERT INTO observations VALUES(?,?,?,?)",
                     (scenario, evidence["end_ms"], payload,
                      json.dumps(settlement, allow_nan=False) if settlement else None))
        return ("settled", settlement) if settlement else ("pending", None)


def assess_reserve(conn, scenario, *, breaker, daily, loss_bound, candidate_risk):
    """Stress the existing breaker in memory. This is not an order permit.

    The caller must independently establish a worst-case debit including fees
    and funding. Never substitute zero for an unavailable bound. Model only
    a single missing closing fill, not an unconfirmed entry or multiple gaps.
    """
    from core.llm_scenario import update_circuit_breaker

    pending = conn.execute("""
        SELECT o.scenario,o.payload FROM observations o
        WHERE settlement IS NULL AND NOT EXISTS (
            SELECT 1 FROM observations n WHERE o.scenario=n.scenario AND n.end_ms>o.end_ms)
    """).fetchall()
    if len(pending) != 1 or pending[0][0] != scenario:
        return "not_single_pending"
    data = json.loads(pending[0][1])
    accounting = reconcile_scenario(scenario, data["evidence"], data["orders"], data["snapshot"],
                                    funding_schedule=data["schedule"])
    if accounting["reasons"] != ["position_quantity_mismatch"]:
        return "order_uncertain"
    outstanding = [o["role"] for o in data["orders"] if not o["terminal"]]
    if outstanding != ["exit"] or not any(o["role"] == "entry" and
            Decimal(str(o["cumulative_qty"])) > 0 for o in data["orders"]):
        return "order_uncertain"
    if (loss_bound is None or candidate_risk is None or daily.get("complete") is not True
            or scenario in breaker.get("completed_ids", [])):
        return "unverified_risk"
    reserve, risk = (Decimal(str(x)) for x in (loss_bound, candidate_risk))
    _require(reserve.is_finite() and risk.is_finite() and reserve > 0 and risk > 0,
             "invalid risk bound")
    stressed = update_circuit_breaker(
        breaker, day=daily["day"], day_start_equity=daily["day_start_equity"],
        daily_net_pnl=float(Decimal(str(daily["daily_net_pnl"])) - reserve - risk),
        completed_scenario_id=scenario, completed_net_pnl=-float(reserve))
    return "blocked" if stressed["blocked"] else "within_simulated_budget"
