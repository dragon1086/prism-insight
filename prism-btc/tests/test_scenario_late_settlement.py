import copy
import sqlite3

import pytest

from analysis.scenario_late_settlement import assess_reserve, observe
from tests.test_scenario_accounting import fixture


def inputs():
    evidence, orders, snapshot, schedule = fixture()
    snapshot["exchange_flat"] = True
    complete = dict(evidence=evidence, orders=orders, snapshot=snapshot, schedule=schedule)
    pending = copy.deepcopy(complete)
    pending["orders"][-1].update(terminal=False, cumulative_qty=0)
    pending["evidence"]["trades"].pop()
    pending["evidence"]["end_ms"] = 25
    return pending, complete


def test_delayed_exit_once_after_restart(tmp_path):
    path = tmp_path / "journal"
    pending, complete = inputs()
    db = sqlite3.connect(path)
    assert observe(db, 'x', **pending) == ('pending', None)
    db.close()
    with sqlite3.connect(path) as db:
        assert observe(db, 'x', **complete)[1]['net_pnl'] == 9.7
        assert observe(db, 'x', **complete) == ('duplicate', None)
        with pytest.raises(ValueError, match='execution reused'):
            observe(db, 'y', **complete)
        assert db.execute('SELECT count(settlement) FROM observations').fetchone() == (1,)


def test_tampered_or_stale_evidence_cannot_settle():
    pending, complete = inputs()
    with sqlite3.connect(':memory:') as db:
        observe(db, 'x', **pending)
        complete['evidence']['trades'][0]['fee'] = '1'
        with pytest.raises(ValueError, match='changed financial'):
            observe(db, 'x', **complete)
        pending['evidence']['end_ms'] -= 1
        with pytest.raises(ValueError, match='stale'):
            observe(db, 'x', **pending)
        pending['snapshot']['open_orders'] = [{}]
        with pytest.raises(ValueError, match='not verified flat'):
            observe(db, 'x', **pending)


def test_reserve_reuses_loss_limits_without_changing_breaker():
    pending, complete = inputs()
    with sqlite3.connect(':memory:') as db:
        observe(db, 'x', **pending)
        breaker = {}
        daily = dict(day='day', complete=True, day_start_equity=1000, daily_net_pnl=0)
        def check(bound):
            return assess_reserve(db, 'x', breaker=breaker, daily=daily,
                                  loss_bound=bound, candidate_risk=10)
        assert check(None) == 'unverified_risk'
        assert check(10) == 'within_simulated_budget'
        assert check(30) == 'blocked'
        assert breaker == {}
        breaker['consecutive_losses'] = 2
        assert check(10) == 'blocked'
        assert breaker == {'consecutive_losses': 2}
        observe(db, 'x', **complete)
        assert check(10) == 'not_single_pending'


def test_trading_database_refused_and_existing_transaction_untouched():
    pending, _ = inputs()
    with sqlite3.connect(':memory:') as db:
        db.execute('CREATE TABLE llm_scenario_state(body)')
        with pytest.raises(ValueError, match='trading database'):
            observe(db, 'x', **pending)
        db.execute("INSERT INTO llm_scenario_state VALUES('keep')")
        with pytest.raises(ValueError, match='dedicated journal'):
            observe(db, 'x', **pending)
        assert db.in_transaction
