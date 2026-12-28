"""B3 all-entries worker (one market per process). Read-only market/holdings access.

Each tick: reconcile campaigns whose legacy row is gone (close with the recorded
strategy exit), then, within two minutes after a completed 5-minute boundary,
assemble current evidence and let the v3-ae policy book a virtual (SHADOW) add.
For micro-split LIVE campaigns it also evaluates the holding's scenario-based
``add_plan`` (5-minute closes in session, daily-close confirmations once just before the
close) and hands a qualified add to the injected LIVE executor; the fixed ladder
never orders. Any missing input leaves the campaign waiting.
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from prism_core import rail_add, weight_cap
from prism_core.oneil_adaptive_policy import _hash, _time

TABLES = {"KR": ("stock_holdings", "trading_history"), "US": ("us_stock_holdings", "us_trading_history")}
# Complete literal statements per market; no query text is built at runtime.
_PORTFOLIO_SQL = {
    "KR": "SELECT id, ticker, scenario FROM stock_holdings WHERE account_key=?",
    "US": "SELECT id, ticker, scenario FROM us_stock_holdings WHERE account_key=?",
}
_HOLDING_SQL = {
    "KR": "SELECT id, ticker, account_key, scenario, stop_loss FROM stock_holdings "
          "WHERE id=? AND ticker=? AND account_key=?",
    "US": "SELECT id, ticker, account_key, scenario, stop_loss FROM us_stock_holdings "
          "WHERE id=? AND ticker=? AND account_key=?",
}
_HISTORY_SQL = {
    "KR": "SELECT buy_date, sell_date, sell_price, exit_kind FROM trading_history "
          "WHERE ticker=? AND account_key=? ORDER BY sell_date",
    "US": "SELECT buy_date, sell_date, sell_price, exit_kind FROM us_trading_history "
          "WHERE ticker=? AND account_key=? ORDER BY sell_date",
}
# Stop/trend-exit loop state (tools/hardstop_seller.py, tools/trend_exit_seller.py); optional tables.
_LOOP_SQL = ("SELECT submitted_ts FROM loop_a_inflight_orders WHERE ticker=? AND market=?",
             "SELECT submitted_ts FROM loop_b_inflight_orders WHERE ticker=? AND market=?")
_BREACH_SQL = "SELECT last_breach_date FROM loop_b_position_state WHERE ticker=? AND market=?"
DB_LOCAL = ZoneInfo("Asia/Seoul")  # legacy rows store server-local (KST) timestamps for both markets
EVALUATION_WINDOW = timedelta(seconds=90)  # live-capture clock allows 120 s incl. fetch
# Daily-close confirmations (user decision 2026-11-10): judged once shortly before the close with the
# latest price as today's close (the afternoon price counts as the close) and ordered in session, so KR
# buys at market into the 15:20-15:30 closing auction and subscribers follow the same day. Before, they
# waited for the final daily bar (KR 16:00, US 16:15 NY) and became next-day reserved orders.
CLOSE_LEAD = {"KR": timedelta(minutes=10), "US": timedelta(minutes=15)}
CLOSE_CUTOFF = timedelta(minutes=2)  # leave time for the order to reach the session


def in_close_window(market, moment, close_at):
    """True from CLOSE_LEAD before the session close until CLOSE_CUTOFF before it."""
    return close_at - CLOSE_LEAD[market] <= moment < close_at - CLOSE_CUTOFF


def provisional_daily(bars, price, trade_date, open_at):
    """Today's daily bar before the close: completed 5m bars plus the latest price as the close.

    None unless the first bar starts at the open (an unknown open stays unknown). ``volume`` is
    only so far; the add plan judges its pace against the same elapsed time (``prior_cumulative``).
    """
    if not bars or _time(bars[0]["start_at"]) != _time(open_at) or not price:
        return None
    price = float(price)  # the KR quote provider returns the price as a string
    return dict(date=trade_date, open=bars[0]["open"], high=max(max(b["high"] for b in bars), price),
                low=min(min(b["low"] for b in bars), price), close=price,
                volume=sum(b["volume"] for b in bars), provisional=True)


# Conditions held but a code safety rail blocked the add (recorded once per plan/session/scenario).
RAIL_BLOCKS = frozenset({"RISK_LIMIT", "CHASE_LIMIT", "PYRAMID_STEP", "STEP_TOO_LARGE"})


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def _trace(market, campaign):
    """decision_id/trace_id of the position, so add events join the trade's trace (observation only)."""
    from prism_core.trace_ids import trade_trace
    decision = (campaign.get("plan") or {}).get("source_decision_ref") or None
    return {"decision_id": decision,
            "trace_id": trade_trace(market, decision_id=decision, position_id=campaign.get("position_id"))}


def _identity(plan, position_id):
    return dict(symbol=plan["symbol"], position_id=position_id,
                source_decision_ref=plan["source_decision_ref"],
                price_basis_ref=plan["setup"]["price_basis_ref"])


def _local(text):
    return datetime.strptime(str(text)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=DB_LOCAL)


class B3AeWorker:
    def __init__(self, market, *, store, holdings_db, providers, clock=utc_now, max_slots=10):
        if market not in TABLES:
            raise ValueError("unsupported market")
        self.market, self.store, self.holdings_db = market, store, str(holdings_db)
        self.providers, self.clock, self.max_slots = providers, clock, max_slots
        self._close_done, self._announced = set(), set()
        self._rail_done, self._rail_executed = set(), set()  # (campaign, session) of the bull add rail
        self._late_done, self._late_executed = set(), set()  # (campaign, session) of the late add and its stop
        self._cap_done = set()  # sessions whose weight cap pass (prism_core/weight_cap.py) finished
        self._day_tally = {}   # (campaign, plan_hash, session) -> per-scenario wait reasons, emitted at the close

    def _reader(self):
        db = sqlite3.connect(f"file:{self.holdings_db}?mode=ro", uri=True, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    def _portfolio(self, db, account_key, now):
        rows = db.execute(_PORTFOLIO_SQL[self.market], (account_key,)).fetchall()
        positions, sectors = [], []
        for row in rows:
            scenario = json.loads(row["scenario"] or "{}")
            positions.append(dict(position_id=f"legacy:{self.market}:{row['id']}", symbol=row["ticker"],
                                  source_decision_ref=scenario.get("_decision_id"), account_key=account_key))
            if scenario.get("sector"):
                sectors.append(scenario["sector"])
        return dict(observed_at=now, source_ref=_hash([positions, sectors, now]), account_key=account_key,
                    positions=positions, slots_used=len(positions), max_slots=self.max_slots,
                    scenario_sectors=sectors, max_same_sector=3, sector_concentration_ratio=.3,
                    minimum_holdings_for_ratio=4)

    def _reconcile_exit(self, db, campaign):
        """Legacy row gone: close with the first recorded strategy exit after the entry."""
        entered = _time(campaign["plan"]["created_at"])
        for row in db.execute(_HISTORY_SQL[self.market], (campaign["symbol"], campaign["account_key"])):
            try:
                bought, sold = _local(row["buy_date"]), _local(row["sell_date"])
            except (TypeError, ValueError):
                continue
            if abs(bought - entered) <= timedelta(minutes=10) and sold >= bought:
                return self.store.close(market=self.market, account_key=campaign["account_key"],
                                        position_id=campaign["position_id"], exit_price=row["sell_price"],
                                        exit_at=sold.astimezone(timezone.utc).isoformat(),
                                        reason=f"RECONCILED:{row['exit_kind'] or 'exit'}")
        return None

    def _evidence(self, db, campaign, row, now, as_of):
        from prism_core.oneil_input_bridge import assemble_evidence
        from prism_core.oneil_runtime_inputs import current_gates

        plan, position_id = campaign["plan"], campaign["position_id"]
        scenario = json.loads(row["scenario"] or "{}")
        started = self.clock()
        intraday = self.providers["intraday"](plan["symbol"], as_of, started)
        quote = dict(_identity(plan, position_id), **self.providers["quote"](plan, position_id, self.clock()))
        market = self.providers["market"]()
        current = self.clock()  # after every input, so none is observed in the future
        gates = current_gates(plan=plan, position_id=position_id, scenario=scenario, quote=quote,
                              portfolio=self._portfolio(db, campaign["account_key"], current),
                              market=market, now=current, phase="ADD")
        return assemble_evidence(plan=plan, setup_input=dict(status="OK", setup=plan["setup"]),
                                 intraday_input=intraday, quote=quote, gates=gates, now=current), current

    def _b3_step(self, db, campaign, row, now, boundary):
        """B3 v3-ae ladder: SHADOW virtual ledger only (never a LIVE order since 2026-10-02)."""
        try:
            evidence, current = self._evidence(db, campaign, row, now, boundary.isoformat())
        except ValueError as error:
            # A thin stock with no print for 2 minutes (BKH, 2026-10-27) or one Yahoo miss (IOVA, 10/28)
            # is input not ready yet, not a fault.
            if str(error) not in ("QUOTE_STALE_OR_FUTURE", "QUOTE_UNAVAILABLE"):
                raise
            return dict(campaign_id=campaign["campaign_id"], status="WAIT", reason=[str(error)])
        if evidence["status"] != "OK":
            return dict(campaign_id=campaign["campaign_id"], status="WAIT", reason=evidence["reason_codes"])
        decision = self.store.evaluate(campaign["campaign_id"], evidence["evidence"], now=current,
                                       current_stop=row["stop_loss"] or campaign["plan"]["initial_stop"])
        return dict(campaign_id=campaign["campaign_id"], status=decision["action"], reason=decision["reason"],
                    target=decision["target_allocation"], mode=campaign.get("mode", "SHADOW"))

    def _plans_on(self):
        from prism_core import micro_split_live
        return ("add_inputs" in self.providers and "live_add" in self.providers
                and micro_split_live.plan_adds_enabled(self.market))

    def _sell_day_block(self, db, symbol, session_date, now):
        """A stop/trend-exit loop order or a trend breach today blocks adds (read-only, tables optional)."""
        from prism_core.add_plan import SESSIONS
        zone = SESSIONS[self.market][0]
        for sql in _LOOP_SQL:
            try:
                rows = db.execute(sql, (symbol, self.market)).fetchall()
            except sqlite3.Error:
                continue
            for (stamp,) in rows:
                try:
                    if _time(stamp).astimezone(zone).date().isoformat() == session_date:
                        return "LOOP_SELL_ORDER"
                except (TypeError, ValueError):
                    continue
        try:
            row = db.execute(_BREACH_SQL, (symbol, self.market)).fetchone()
        except sqlite3.Error:
            row = None
        if row and row[0] in {session_date, _time(now).date().isoformat()}:
            return "TREND_BREACH"
        return None

    def _plan_step(self, db, campaign, row, phase, now=None):
        """Evaluate the holding's add_plan (LIVE micro-split) and hand a qualified add to the LIVE executor."""
        from observability.events import emit_event
        from prism_core import add_plan, micro_split_live

        now = now or self.clock()
        cid, symbol = campaign["campaign_id"], campaign["symbol"]
        out = dict(campaign_id=cid, kind="add_plan", phase=phase)
        block = micro_split_live.record(json.loads(row["scenario"] or "{}"))
        today = _time(now).astimezone(add_plan.SESSIONS[self.market][0]).date().isoformat()
        plan = add_plan.plan_for_session(block or {}, today) or {}
        if block is None or plan.get("status") != "ACTIVE" or plan.get("valid_for") != today:
            return dict(out, status="WAIT", reason="NO_ACTIVE_PLAN_FOR_SESSION")
        if rail_add.slot_ceiling(block) - Decimal(str(block["allocation"])) < rail_add.MIN_STEP < rail_add.late_above(block):
            return dict(out, status="WAIT", reason="FULL_WITH_LATE_ADD")  # one slot together with the late leg
        legs = block["legs"]
        # After today's first add the acceleration rail needs the matched volume pace, so the
        # provider fetches it once the price reaches the acceleration level (+8% over the entry).
        added_today = any(leg.get("kind") == "ADD" and leg.get("session") == today for leg in legs)
        pace_above = add_plan.acceleration_price(legs[0]["price"]) if added_today else None
        evidence = self.providers["add_inputs"](symbol, now, phase, plan, pace_above=pace_above)
        current = self.clock()
        state = dict(allocation=block["allocation"], legs=legs, initial_entry=legs[0]["price"],
                     initial_stop=campaign["plan"]["initial_stop"],
                     current_stop=row["stop_loss"] or campaign["plan"]["initial_stop"],
                     fee_rate=campaign["plan"]["fee_rate"],
                     entry_session=add_plan.entry_session_date(self.market, legs[0]["at"]).isoformat(),
                     blocked=self._sell_day_block(db, symbol, (evidence or {}).get("session_date") or today, current))
        decision = add_plan.evaluate_plan(plan, state, evidence, now=current)
        out.update(status=decision["action"], reason=decision["reason"])
        self._tally_day(cid, campaign, symbol, plan, today, decision, phase, current,
                        allocation=float(block["allocation"]), price=(evidence or {}).get("price"))
        attributes = {"campaign_id": cid, "slot_allocation": float(block["allocation"]),
                      "plan_hash": plan.get("plan_hash"), "phase": phase, "reason": decision["reason"]}
        service = f"prism-{self.market.lower()}-micro-split"
        if decision["action"] == "INVALIDATED":
            key = (plan.get("plan_hash"), decision["reason"])
            if key not in self._announced:
                self._announced.add(key)
                self.store.record_event(cid, current, "add_plan.invalidated", attributes)
                emit_event("micro_split.add_plan_invalidated", service=service, market=self.market, ticker=symbol,
                           position_id=campaign["position_id"], **_trace(self.market, campaign), attributes=attributes)
            return out
        if decision["action"] != "ADD":
            out["reasons"] = decision.get("reasons")
            self._record_rail_blocks(cid, campaign, symbol, current, decision, state, attributes,
                                     price=(evidence or {}).get("price"))
            return out
        meta = {k: decision[k] for k in ("scenario_id", "scenario_type", "lens", "plan_hash", "trigger_price",
                                         "rationale")}
        meta["session"] = decision["session_date"]
        if decision.get("rail"):
            meta.update(rail=decision["rail"], acceleration=decision.get("acceleration"))
        attributes.update(scenario_id=decision["scenario_id"], scenario_type=decision["scenario_type"],
                          lens=decision["lens"], target_allocation=decision["target_allocation"],
                          price=decision["price"], trigger_price=decision["trigger_price"],
                          risk_clipped=decision["risk_clipped"], rail=decision.get("rail"),
                          acceleration=decision.get("acceleration"),
                          planned_target=decision.get("planned_target"), current_stop=state["current_stop"],
                          initial_stop=state["initial_stop"])
        self.store.record_event(cid, current, "add_plan.qualified", attributes)
        emit_event("micro_split.add_plan_qualified", service=service, market=self.market, ticker=symbol,
                   position_id=campaign["position_id"], **_trace(self.market, campaign), attributes=attributes)
        live = self.providers["live_add"](campaign, dict(target_allocation=decision["target_allocation"],
                                                         price=decision["limit_price"], bar_end=decision["key"],
                                                         add_plan=meta), current)
        out["live"] = {k: live.get(k) for k in ("status", "allocation", "cash")}
        out["submitted"] = bool((live.get("broker") or {}).get("success"))
        self.store.record_event(cid, current, "add_plan.executed", dict(attributes, live=out["live"]))
        return out

    def _tally_day(self, cid, campaign, symbol, plan, today, decision, phase, now, *, allocation, price):
        """Count each scenario's wait reason through the session; one summary event at the close.

        Why (2026-11-08): only rail blocks reached the ledger, so a later review could not tell
        whether a scenario never reached its price, failed a volume/zone/bar condition, or was
        never profitable. A worker restart loses the counts so far: ``evaluations`` and
        ``first_at`` show how much of the session the summary covers.
        """
        key = (cid, plan.get("plan_hash"), today)
        for stale in [k for k in self._day_tally if k[0] == cid and k[2] != today]:
            self._day_tally.pop(stale)
        tally = self._day_tally.setdefault(key, {"evaluations": 0, "first_at": now, "plan": {}, "scenarios": {},
                                                 "added": []})
        tally["evaluations"] += 1
        tally["last_at"] = now
        reasons = decision.get("reasons") or {}
        for sid, why in reasons.items():
            entry = tally["scenarios"].setdefault(sid, {"reasons": {}, "last": None})
            entry["reasons"][why] = entry["reasons"].get(why, 0) + 1
            entry["last"] = why
        if decision["action"] == "ADD":
            tally["added"].append({"scenario_id": decision.get("scenario_id"), "at": now, "price": decision.get("price")})
        elif not reasons:  # a plan-level wait (NOT_PROFITABLE, SELL_DAY_BLOCK, PRICE_MISSING, ...)
            tally["plan"][decision["reason"]] = tally["plan"].get(decision["reason"], 0) + 1
        if phase != "CLOSE" or str(decision.get("reason", "")).startswith("EVIDENCE_"):
            return
        from observability.events import emit_event
        self._day_tally.pop(key, None)
        attributes = {"campaign_id": cid, "plan_hash": plan.get("plan_hash"), "session_date": today,
                      "slot_allocation": allocation, "close_price": price, "outcome": decision["action"],
                      "evaluations": tally["evaluations"], "first_at": tally["first_at"],
                      "last_at": tally["last_at"], "plan_waits": tally["plan"], "scenarios": tally["scenarios"],
                      "added": tally["added"]}
        self.store.record_event(cid, now, "add_plan.day_summary", attributes)
        emit_event("micro_split.add_plan_day_summary", service=f"prism-{self.market.lower()}-micro-split",
                   market=self.market, ticker=symbol, position_id=campaign["position_id"],
                   **_trace(self.market, campaign), attributes=attributes)

    def _record_rail_blocks(self, cid, campaign, symbol, now, decision, state, attributes, *, price=None):
        """Once per plan/session/scenario: a scenario whose conditions held but a safety rail blocked it.

        Evidence only (docs/TWO_WEEK_REVIEW_ko.md): the price at the block lets a later close
        judge the rail (risk clip on the effective stop, chase limit, pyramid step).
        """
        from observability.events import emit_event
        from prism_core import add_plan
        blocked = {sid: why for sid, why in (decision.get("reasons") or {}).items() if why in RAIL_BLOCKS}
        for sid, why in sorted(blocked.items()):
            key = ("rail", decision.get("plan_hash"), decision.get("session_date"), sid, why)
            if key in self._announced:
                continue
            self._announced.add(key)
            data = dict(attributes, scenario_id=sid, block=why, session_date=decision.get("session_date"),
                        rail=add_plan.ACCELERATION if sid == add_plan.ACCELERATION else None,
                        acceleration=decision.get("acceleration"), current_stop=state["current_stop"],
                        initial_stop=state["initial_stop"], price=price)
            self.store.record_event(cid, now, "add_plan.rail_blocked", data)
            emit_event("micro_split.add_blocked", service=f"prism-{self.market.lower()}-micro-split",
                       market=self.market, ticker=symbol, position_id=campaign["position_id"],
                       **_trace(self.market, campaign), attributes=data)

    def once(self):
        now = self.clock()
        result = dict(contract="b3-ae-worker-v1", market=self.market, at=now, rows=[],
                      orders_submitted=0, status="OUTSIDE_REGULAR_SESSION")
        moment = _time(now)
        session_open = self.providers["session_open"](moment)
        boundary = moment.replace(minute=moment.minute - moment.minute % 5, second=0, microsecond=0)
        evaluate = session_open and moment - boundary <= EVALUATION_WINDOW
        plans_on = self._plans_on()
        close_day = self.providers["close_ready"](moment) if plans_on and "close_ready" in self.providers else None
        rail_on = plans_on and "previous_regime" in self.providers and rail_add.enabled(self.market)
        late_on = plans_on and {"previous_regime", "late_stop"} <= self.providers.keys()
        late_new = late_on and rail_add.late_enabled(self.market)
        cap_day = (self.providers["close_ready"](moment) if weight_cap.enabled(self.market)
                   and {"close_ready", "weight_cap"} <= self.providers.keys() else None)
        db = self._reader()
        try:
            for campaign in self.store.active(self.market):
                match = re.fullmatch(rf"legacy:{self.market}:(\d+)", campaign["position_id"])
                row = None if match is None else db.execute(
                    _HOLDING_SQL[self.market],
                    (int(match.group(1)), campaign["symbol"], campaign["account_key"])).fetchone()
                if row is None:
                    closed = self._reconcile_exit(db, campaign)
                    result["rows"].append(dict(campaign_id=campaign["campaign_id"],
                                               status="CLOSED" if closed else "LEGACY_ROW_MISSING"))
                    continue
                live = plans_on and campaign.get("mode") == "LIVE"
                steps = []
                if evaluate:
                    steps.append((self._b3_step, (now, boundary)))
                    if live:
                        steps.append((self._plan_step, ("INTRADAY", None)))
                if live and close_day and (campaign["campaign_id"], close_day) not in self._close_done:
                    steps.append((self._close_step, (close_day,)))
                if live and close_day and rail_on and (campaign["campaign_id"], close_day) not in self._rail_done:
                    steps.append((self._rail_step, (close_day,)))  # after the AI close add, like the engine
                # A row that already triggered keeps its leg's stop after the switch is turned off.
                if (live and close_day and late_on and (late_new or campaign.get("late_trigger"))
                        and (campaign["campaign_id"], close_day) not in self._late_done):
                    steps.append((self._late_step, (close_day,)))  # after the rail, like the engine
                for step, args in steps:
                    try:
                        row_result = step(db, campaign, row, *args)
                    except Exception as error:  # noqa: BLE001 - one campaign never stops the others
                        row_result = dict(campaign_id=campaign["campaign_id"], status="ERROR",
                                          error_type=type(error).__name__, detail=str(error)[:120])
                    result["orders_submitted"] += int(bool(row_result.pop("submitted", False)))
                    result["rows"].append(row_result)
        finally:
            db.close()
        if cap_day and cap_day not in self._cap_done:  # after every add of the close window, like the engine
            try:
                result["weight_cap"] = self.providers["weight_cap"](cap_day, now)
            except Exception as error:  # noqa: BLE001 - the cap never stops the worker
                result["weight_cap"] = dict(status="ERROR", error_type=type(error).__name__, detail=str(error)[:120])
            if result["weight_cap"].get("status") not in ("WAIT", "ERROR"):  # those retry on the next tick
                self._cap_done.add(cap_day)
            result["orders_submitted"] += int(result["weight_cap"].get("orders", 0))
        result["status"] = "COMPLETED" if session_open or close_day or cap_day else result["status"]
        result["completed_at"] = self.clock()
        return result

    def _close_step(self, db, campaign, row, close_day):
        """Daily-close confirmation once per session after the close data is complete."""
        out = self._plan_step(db, campaign, row, "CLOSE", self.clock())
        if not str(out.get("reason", "")).startswith("EVIDENCE_"):
            self._close_done.add((campaign["campaign_id"], close_day))
        return out

    def _rail_step(self, db, campaign, row, today):
        """Bull add rail (prism_core/rail_add.py): buy the step triggered in the previous session, then judge today.

        Runs once per row and session in the close window, after the AI close add, on a fresh read of
        the row. Triggers live on the campaign state (``rail_triggers``, k = their count); a step is
        pending until its leg key is on the row. A stale quote or an unknown regime retries next tick.
        """
        from observability.events import emit_event
        from prism_core import add_plan, micro_split_live

        cid, symbol, done = campaign["campaign_id"], campaign["symbol"], (campaign["campaign_id"], today)
        out = dict(campaign_id=cid, kind="rail_add", phase="CLOSE")
        row = db.execute(_HOLDING_SQL[self.market], (row["id"], row["ticker"], row["account_key"])).fetchone()
        block = micro_split_live.record(json.loads(row["scenario"] or "{}")) if row else None
        if not rail_add.eligible(block):
            self._rail_done.add(done)
            return dict(out, status="SKIP", reason="NOT_ELIGIBLE" if row else "ROW_SOLD")
        try:
            price = float(self.providers["quote"](campaign["plan"], campaign["position_id"], self.clock())["price"])
        except ValueError as error:  # stale or missing quote: input not ready yet
            return dict(out, status="WAIT", reason=str(error))
        current = self.clock()
        previous = rail_add.previous_session(self.market, date.fromisoformat(today)).isoformat()
        triggers = list(campaign.get("rail_triggers") or [])
        used = {leg.get("bar_end") for leg in block["legs"]}
        last = triggers[-1] if triggers else None
        pending = last if last and rail_add.key(last["session"], last["step"]) not in used else None
        if pending and pending["session"] == today:
            self._rail_done.add(done)
            return dict(out, status="WAIT", reason="PENDING")
        if pending and pending["session"] == previous and done not in self._rail_executed:
            self._rail_executed.add(done)
            out["execution"] = self._rail_execute(db, campaign, block, pending, price, today, current)
            out["submitted"] = out["execution"].pop("submitted", False)
        elif pending and pending["session"] != previous:
            out["expired_step"] = pending["step"]  # its execution session passed without the worker
        if add_plan.entry_session_date(self.market, block["legs"][0]["at"]).isoformat() == today:
            self._rail_done.add(done)
            return dict(out, status="WAIT", reason="ENTRY_SESSION")
        label = self.providers["previous_regime"](previous)
        if label is None:  # unknown is not bull: no trigger; retried next tick inside the window
            return dict(out, status="WAIT", reason="REGIME_UNKNOWN", previous_session=previous)
        self._rail_done.add(done)
        k, first = len(triggers), block["legs"][0]["price"]
        need = rail_add.level(first, k)
        if label not in rail_add.BULL_PREVIOUS:
            return dict(out, status="WAIT", reason="PREVIOUS_SESSION_NOT_BULL", label=label)
        if Decimal(str(price)) < need:
            return dict(out, status="WAIT", reason="BELOW_LEVEL", level=float(need))
        trigger = dict(session=today, step=k + 1, close=price, level=str(need), first_price=str(first),
                       previous_session=previous, previous_label=label)
        self.store.update_data(cid, rail_triggers=[*triggers, trigger])
        self.store.record_event(cid, current, "rail_add.triggered", trigger)
        emit_event("micro_split.rail_add_triggered", service=f"prism-{self.market.lower()}-micro-split",
                   market=self.market, ticker=symbol, position_id=campaign["position_id"],
                   **_trace(self.market, campaign), attributes=dict(trigger, campaign_id=cid))
        return dict(out, status="TRIGGERED", step=k + 1)

    def _late_step(self, db, campaign, row, today):
        """Late add (prism_core/rail_add.py, LATE_*): the leg's own stop, yesterday's buy, then today's trigger.

        Once per row and session in the close window, after the rail, on a fresh read of the row. The
        campaign state holds the row's one trigger (``late_trigger``) and the leg's stop signal
        (``late_stop``); the leg and its sale are read from the row. A stale quote or an unknown regime
        retries next tick. The buy expires when its session passes without the worker; the stop never does.
        """
        from observability.events import emit_event
        from prism_core import add_plan, micro_split_live

        cid, done = campaign["campaign_id"], (campaign["campaign_id"], today)
        out = dict(campaign_id=cid, kind="late_add", phase="CLOSE")
        row = db.execute(_HOLDING_SQL[self.market], (row["id"], row["ticker"], row["account_key"])).fetchone()
        block = micro_split_live.record(json.loads(row["scenario"] or "{}")) if row else None
        if not rail_add.eligible(block):
            self._late_done.add(done)
            return dict(out, status="SKIP", reason="NOT_ELIGIBLE" if row else "ROW_SOLD")
        try:
            price = float(self.providers["quote"](campaign["plan"], campaign["position_id"], self.clock())["price"])
        except ValueError as error:  # stale or missing quote: input not ready yet
            return dict(out, status="WAIT", reason=str(error))
        current = self.clock()
        previous = rail_add.previous_session(self.market, date.fromisoformat(today)).isoformat()
        event = dict(service=f"prism-{self.market.lower()}-micro-split", market=self.market,
                     ticker=campaign["symbol"], position_id=campaign["position_id"],
                     **_trace(self.market, campaign))
        session_of = lambda stamp: add_plan.entry_session_date(self.market, stamp).isoformat()  # noqa: E731
        leg, trigger, stop = rail_add.late_leg(block), campaign.get("late_trigger"), campaign.get("late_stop")
        if leg is not None:  # bought: only its own stop is left
            if rail_add.late_leg_sold(block) or (stop or {}).get("done"):
                self._late_done.add(done)
                return dict(out, status="SKIP", reason="LATE_LEG_CLOSED")
            if stop and stop["session"] != today:  # signalled at an earlier close: sold in this close phase
                if done in self._late_executed or self._sell_day_block(db, campaign["symbol"], today, current):
                    self._late_done.add(done)  # one attempt a session; a sell day leaves it to the next one
                    return dict(out, status="WAIT", reason="STOP_PENDING")
                self._late_executed.add(done)
                result = self.providers["late_stop"](campaign, today, price, current)
                status = result.get("status")
                if status not in ("SOLD", "NOTHING_TO_SELL", "NO_LATE_LEG", "ROW_MISSING"):
                    return dict(out, status="WAIT", reason="STOP_NOT_EXECUTED", detail=status)  # next session
                data = dict(stop, execute_session=today, price=price, result=status)
                self.store.update_data(cid, late_stop=dict(stop, done=today, result=status))
                self.store.record_event(cid, current, "late_add.stop_executed", data)
                self._late_done.add(done)
                return dict(out, status="STOP_SOLD" if status == "SOLD" else "STOP_SKIPPED", reason=status,
                            submitted=bool(result.get("order_success")))
            self._late_done.add(done)
            if stop:
                return dict(out, status="WAIT", reason="STOP_PENDING")
            if session_of(leg["at"]) == today or not rail_add.late_stopped(price, leg["price"]):
                return dict(out, status="WAIT", reason="ABOVE_STOP")  # never judged on the fill session
            stop = dict(session=today, close=price, leg_price=leg["price"])
            self.store.update_data(cid, late_stop=stop)
            self.store.record_event(cid, current, "late_add.stop_signalled", stop)
            emit_event("micro_split.late_add_stop_signalled", **event, attributes=dict(stop, campaign_id=cid))
            return dict(out, status="STOP_SIGNALLED")
        if trigger:  # one trigger per row: bought in the next session's close phase or dropped
            self._late_done.add(done)
            if trigger["session"] != previous or done in self._late_executed:
                return dict(out, status="WAIT", reason="PENDING" if trigger["session"] == today else "TRIGGER_USED")
            self._late_executed.add(done)
            execution = self._late_execute(db, campaign, block, trigger, price, today, current)
            return dict(out, status=execution["status"], execution=execution,
                        submitted=execution.pop("submitted", False))
        if session_of(block["legs"][0]["at"]) == today:
            self._late_done.add(done)
            return dict(out, status="WAIT", reason="ENTRY_SESSION")
        label = self.providers["previous_regime"](previous)
        if label is None:  # unknown is not bull: no trigger; retried next tick inside the window
            return dict(out, status="WAIT", reason="REGIME_UNKNOWN", previous_session=previous)
        self._late_done.add(done)
        first = block["legs"][0]["price"]
        need = rail_add.late_level(first)
        if Decimal(str(price)) < need:
            return dict(out, status="WAIT", reason="BELOW_LEVEL", level=float(need))
        if label not in rail_add.LATE_BULL_PREVIOUS:  # stays eligible for the first bull session above the level
            return dict(out, status="WAIT", reason="PREVIOUS_SESSION_NOT_BULL", label=label)
        trigger = dict(session=today, close=price, level=str(need), first_price=str(first),
                       previous_session=previous, previous_label=label)
        self.store.update_data(cid, late_trigger=trigger)
        self.store.record_event(cid, current, "late_add.triggered", trigger)
        emit_event("micro_split.late_add_triggered", **event, attributes=dict(trigger, campaign_id=cid))
        return dict(out, status="TRIGGERED")

    def _late_execute(self, db, campaign, block, trigger, price, today, now):
        """Hand yesterday's late-add trigger to the LIVE executor (which sizes it under the row lock)."""
        cid = campaign["campaign_id"]
        data = dict(trigger, execute_session=today, price=price, slot_allocation=block["allocation"])
        blocked = self._sell_day_block(db, campaign["symbol"], today, now)
        if blocked:
            self.store.record_event(cid, now, "late_add.dropped", dict(data, reason=blocked))
            return {"status": "DROPPED", "reason": blocked}
        gain = (Decimal(str(trigger["close"])) / Decimal(trigger["first_price"]) - 1) * 100
        meta = dict(rail=rail_add.LATE, session=today, trigger_session=trigger["session"],
                    trigger_price=float(trigger["level"]), trigger_close=trigger["close"],
                    gain_pct=float(gain.quantize(Decimal("0.01"))), previous_label=trigger["previous_label"])
        live = self.providers["live_add"](campaign, dict(price=price, bar_end=rail_add.late_key(trigger["session"]),
                                                         add_plan=meta), now)
        result = {k: live.get(k) for k in ("status", "allocation", "cash")}
        self.store.record_event(cid, now, "late_add.executed", dict(data, live=result))
        return dict(result, submitted=bool((live.get("broker") or {}).get("success")))

    def _rail_execute(self, db, campaign, block, pending, price, today, now):
        """Hand the pending rail step to the LIVE executor (which re-sizes it under the row lock)."""
        cid = campaign["campaign_id"]
        target = rail_add.target(block)
        data = dict(pending, execute_session=today, price=price, slot_allocation=block["allocation"],
                    target_allocation=None if target is None else str(target))
        blocked = self._sell_day_block(db, campaign["symbol"], today, now)
        if blocked or target is None:
            reason = blocked or "BELOW_MIN_STEP"
            self.store.record_event(cid, now, "rail_add.dropped", dict(data, reason=reason))
            return {"status": "DROPPED", "reason": reason}
        gain = (Decimal(str(pending["close"])) / Decimal(pending["first_price"]) - 1) * 100
        meta = dict(rail=rail_add.RAIL, rail_step=pending["step"], session=today, trigger_session=pending["session"],
                    trigger_price=float(pending["level"]), trigger_close=pending["close"],
                    gain_pct=float(gain.quantize(Decimal("0.01"))), previous_label=pending["previous_label"])
        live = self.providers["live_add"](campaign, dict(target_allocation=str(target), price=price,
                                                         bar_end=rail_add.key(pending["session"], pending["step"]),
                                                         add_plan=meta), now)
        result = {k: live.get(k) for k in ("status", "allocation", "cash")}
        self.store.record_event(cid, now, "rail_add.executed", dict(data, live=result))
        return dict(result, submitted=bool((live.get("broker") or {}).get("success")))


def kr_providers():
    """KIS-backed KR providers; per-day caches for the calendar, trend closes and actions."""
    from cores.market_data.kis_source import KisSource
    from prism_core import add_plan
    from prism_core import b3_ae_inputs_kr as K
    from prism_core.oneil_intraday_inputs import build_intraday_inputs

    source, market, daily = KisSource(), K.MarketSnapshot(), {}

    def calendar(moment):
        key = ("calendar", moment.astimezone(K.SEOUL).date())
        if key not in daily:
            daily.clear()
            daily[key] = K.xkrx_sessions(moment)
        return daily[key]

    def session_open(moment):
        try:
            today = calendar(moment)["sessions"][-1]
        except ValueError:
            return False
        return _time(today["open_at"]) <= moment < _time(today["close_at"])

    def intraday(symbol, as_of, started):
        moment = _time(started)
        cal = calendar(moment)
        day = moment.astimezone(K.SEOUL).date()
        if ("closes", symbol) not in daily:
            daily[("closes", symbol)] = K.prior_closes(source, symbol, cal["sessions"])
            daily[("action", symbol)] = K.corporate_action_today(source, symbol, day)
        rows = K.minute_rows(source, symbol, moment)
        bars = K.five_minute_bars(rows, day, corporate_action_today=daily[("action", symbol)])
        return build_intraday_inputs(
            symbol=symbol, bars=bars, calendar=cal, as_of=as_of, retrieved_at=utc_now(),
            retrieval_started_at=started, price_basis_ref=K.PRICE_BASIS,
            source_ref=_hash(["kis-domestic-minute-5m", symbol, as_of]), kind="LIVE_CAPTURE",
            volume_required=False, market="KR", prior_session_closes=daily[("closes", symbol)])

    def quote(plan, position_id, now):
        return K.quote(source, plan["symbol"])

    def close_ready(moment):
        """Today's session date in the close-confirmation window (15:20-15:28 KST, see CLOSE_LEAD)."""
        try:
            today = calendar(moment)["sessions"][-1]
        except ValueError:
            return None
        return today["trade_date"] if in_close_window("KR", moment, _time(today["close_at"])) else None

    def add_inputs(symbol, now, phase, plan, pace_above=None):
        """Add-plan evidence: completed KIS daily bars, today's 5m bars, quote, matched volume pace.

        The pace is fetched for plans that use it, and for the acceleration rail once the quote
        reaches ``pace_above`` (the worker passes it only after today's first add).
        """
        moment = _time(now)
        try:
            sessions = calendar(moment)["sessions"]
        except ValueError:
            return dict(status="MISSING", reason="NOT_A_SESSION")
        today = sessions[-1]
        if ("add_daily", symbol) not in daily:
            daily[("add_daily", symbol)] = K.daily_bars(source, symbol, sessions[0]["trade_date"],
                                                        sessions[-2]["trade_date"])
        out = dict(status="OK", phase=phase, session_date=today["trade_date"], open_at=today["open_at"],
                   close_at=today["close_at"],
                   daily=[b for b in daily[("add_daily", symbol)] if b["date"] < today["trade_date"]])
        opened, cutoff = _time(today["open_at"]), min(moment, _time(today["close_at"]))
        day = moment.astimezone(K.SEOUL).date()
        rows = K.five_minute_bars(K.minute_rows(source, symbol, moment), day, corporate_action_today=False)
        out["today_bars"] = [
            dict(start_at=b["provider_timestamp"], end_at=(_time(b["provider_timestamp"]) + timedelta(minutes=5))
                 .isoformat(), **{k: b[k] for k in ("open", "high", "low", "close", "volume")})
            for b in rows if opened <= _time(b["provider_timestamp"])
            and _time(b["provider_timestamp"]) + timedelta(minutes=5) <= cutoff]
        out["price"] = K.quote(source, symbol)["price"]
        accelerating = pace_above is not None and float(out["price"] or 0) >= pace_above
        if out["today_bars"] and (phase == "CLOSE" or add_plan.needs_intraday_pace(plan) or accelerating):
            if ("add_curves", symbol) not in daily:
                daily[("add_curves", symbol)] = K.prior_minute_volumes(source, symbol, sessions[:-1])
            end = out["today_bars"][-1]["end_at"]
            elapsed = (_time(end) - opened).total_seconds() / 60
            out["prior_cumulative"] = dict(end_at=end, samples=[
                sum(v for m, v in curve if m < elapsed) for curve in daily[("add_curves", symbol)]])
        if phase == "CLOSE":
            out["today_daily"] = provisional_daily(out["today_bars"], out["price"], today["trade_date"],
                                                   today["open_at"])
            if out["today_daily"] is None:
                return dict(status="MISSING", reason="CLOSE_BAR_UNAVAILABLE")
        return out

    return dict(session_open=session_open, intraday=intraday, quote=quote, market=market,
                close_ready=close_ready, add_inputs=add_inputs)


def us_providers():
    """Existing US providers (yfinance quote/5m bars, S&P/Nasdaq snapshot, NYSE session)."""
    from prism_core import add_plan
    from prism_core.oneil_runtime_inputs import (
        IntradayProvider,
        fetch_market_snapshot,
        fetch_quote,
        quote_input,
    )
    from prism_core.oneil_service import regular_session
    from tools.collect_trend_replay_data import fetch

    intraday_provider, exchanges, cache, plan_cache = IntradayProvider(), {}, {}, {}
    NY = ZoneInfo("America/New_York")
    names = {"NMS": "NASDAQ", "NGM": "NASDAQ", "NCM": "NASDAQ", "NYQ": "NYSE", "ASE": "NYSE"}

    def quote(plan, position_id, now):
        response = fetch_quote(plan["symbol"])
        if response.get("exchange") in names:
            exchanges[plan["symbol"]] = names[response["exchange"]]
        # Judge freshness when the response arrived: a trade printed during the 2-4s fetch is newer
        # than the clock read before it, not a future quote (2026-10-23 BKH/HALO at the open).
        value = quote_input(plan=plan, position_id=position_id, response=response, now=utc_now())
        return {k: value[k] for k in ("price", "observed_at", "source_ref")}

    def intraday(symbol, as_of, started):
        if symbol not in exchanges:
            response = fetch_quote(symbol)
            exchanges[symbol] = names.get(response.get("exchange"), "NYSE")
        return intraday_provider(symbol, as_of, exchanges[symbol])

    def market():
        at = datetime.now(timezone.utc)
        if not cache or (at - cache["at"]).total_seconds() >= 60:
            cache.update(at=at, value=fetch_market_snapshot())
        # A timed-out snapshot (None) is retried after 60s, not kept until restart (2026-10-22 open).
        if cache["value"] is None:
            raise ValueError("MARKET_SNAPSHOT_UNAVAILABLE")
        return cache["value"]

    def schedule(moment):
        """Today's NYSE regular session (trade_date, open, close) or None."""
        import pandas_market_calendars as calendars
        local = moment.astimezone(NY).date()
        frame = calendars.get_calendar("NYSE").schedule(local, local)
        if not len(frame):
            return None
        row = frame.iloc[0]
        return local.isoformat(), row["market_open"].to_pydatetime(), row["market_close"].to_pydatetime()

    def close_ready(moment):
        """Today's session date in the close-confirmation window (15:45-15:58 New York, see CLOSE_LEAD)."""
        today = schedule(moment)
        if today is None:
            return None
        return today[0] if in_close_window("US", moment, today[2]) else None

    def _rows(symbol, interval, start, end):
        response = fetch(dict(market="US", ticker=symbol, interval=interval, start=start.isoformat(),
                              end=end.isoformat()))
        if response.get("status") != "received":
            raise ValueError(f"US_{interval}_UNAVAILABLE")
        return [r for r in response["raw_rows"]
                if all(r.get(k) is not None for k in ("open", "high", "low", "close", "volume"))]

    def _bar(row, **extra):
        return dict(extra, **{k: row[k] for k in ("open", "high", "low", "close", "volume")})

    def add_inputs(symbol, now, phase, plan, pace_above=None):
        try:
            return _add_inputs(symbol, now, phase, plan, pace_above)
        except ValueError as error:
            # One Yahoo miss is missing input the plan waits on, not a fault (FRSH/BKH, 2026-10-28 03:10).
            if not (str(error).startswith("US_") and str(error).endswith("_UNAVAILABLE")):
                raise
            return dict(status="MISSING", reason=str(error))

    def _add_inputs(symbol, now, phase, plan, pace_above=None):
        """Add-plan evidence from yfinance: completed daily bars, today's regular 5m bars, quote, volume pace.

        Prior sessions (daily bars and their 5m volume) are fetched once per symbol and trading day.
        The pace is fetched for plans that use it, and for the acceleration rail once the quote
        reaches ``pace_above`` (the worker passes it only after today's first add).
        """
        moment = _time(now)
        today = schedule(moment)
        if today is None:
            return dict(status="MISSING", reason="NOT_A_SESSION")
        trade_date, opened, closed = today
        key = ("add_prior", symbol)
        if plan_cache.get(key, {}).get("date") != trade_date:
            rows = _rows(symbol, "1d", opened - timedelta(days=45), opened)
            prior = [_bar(r, date=_time(r["provider_timestamp"]).astimezone(NY).date().isoformat()) for r in rows]
            plan_cache[key] = dict(date=trade_date, daily=[b for b in prior if b["date"] < trade_date], minutes=None)
        prior = plan_cache[key]
        out = dict(status="OK", phase=phase, session_date=trade_date, open_at=opened.isoformat(),
                   close_at=closed.isoformat(), daily=prior["daily"])
        step, cutoff = timedelta(minutes=5), min(moment, closed)
        out["today_bars"] = [_bar(r, start_at=r["provider_timestamp"],
                                  end_at=(_time(r["provider_timestamp"]) + step).isoformat())
                             for r in _rows(symbol, "5m", opened, moment)
                             if opened <= _time(r["provider_timestamp"])
                             and _time(r["provider_timestamp"]) + step <= cutoff]
        price = fetch_quote(symbol).get("regularMarketPrice")
        if not price:
            return dict(status="MISSING", reason="QUOTE_UNAVAILABLE")
        out["price"] = price
        accelerating = pace_above is not None and float(price) >= pace_above
        if (out["today_bars"] and (phase == "CLOSE" or add_plan.needs_intraday_pace(plan) or accelerating)
                and len(prior["daily"]) >= 20):
            if prior["minutes"] is None:
                first = datetime.combine(date.fromisoformat(prior["daily"][-20]["date"]), opened.astimezone(NY).timetz())
                prior["minutes"] = _rows(symbol, "5m", first.astimezone(timezone.utc), opened)
            elapsed = _time(out["today_bars"][-1]["end_at"]) - opened
            samples = {}
            for row in prior["minutes"]:
                local = _time(row["provider_timestamp"]).astimezone(NY)
                session_open = local.replace(hour=opened.astimezone(NY).hour, minute=opened.astimezone(NY).minute,
                                             second=0, microsecond=0)
                day = local.date().isoformat()
                samples.setdefault(day, 0.0)
                if session_open <= local and local + step <= session_open + elapsed:
                    samples[day] += row["volume"]
            out["prior_cumulative"] = dict(end_at=out["today_bars"][-1]["end_at"], samples=[
                samples[b["date"]] for b in prior["daily"][-20:] if b["date"] in samples])
        if phase == "CLOSE":
            out["today_daily"] = provisional_daily(out["today_bars"], price, trade_date, opened.isoformat())
            if out["today_daily"] is None:
                return dict(status="MISSING", reason="CLOSE_BAR_UNAVAILABLE")
        return out

    def previous_regime(session_date):
        """US K8b label of a completed session (bull add rail), or None (MISSING) when not computed for it.

        A label is kept for the day; a failure is retried after five minutes.
        """
        from tools.run_reentry_v3_shadow import us_k8b
        at, hit = datetime.now(timezone.utc), plan_cache.get(("k8b", session_date))
        if hit and (hit["label"] or (at - hit["at"]).total_seconds() < 300):
            return hit["label"]
        value = us_k8b(session_date) or {}
        label = value.get("label") if value.get("asof") == session_date else None  # an older session is not D-1
        plan_cache[("k8b", session_date)] = dict(at=at, label=label)
        return label

    return dict(session_open=lambda moment: regular_session(moment.isoformat()), intraday=intraday,
                quote=quote, market=market, close_ready=close_ready, add_inputs=add_inputs,
                previous_regime=previous_regime)
