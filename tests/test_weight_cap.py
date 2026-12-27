"""Per-stock weight cap and late add: the pure decisions (no orders, default off)."""
from decimal import Decimal

from prism_core import rail_add as R
from prism_core import weight_cap as W


def test_cap_is_off_by_default(monkeypatch):
    monkeypatch.delenv(W.SWITCH, raising=False)
    monkeypatch.delenv(R.LATE_SWITCH, raising=False)
    assert not W.enabled("US") and not W.enabled("KR")
    assert not R.late_enabled("US") and not R.late_enabled("KR")
    monkeypatch.setenv(W.SWITCH, "us")
    monkeypatch.setenv(R.LATE_SWITCH, "US, ")
    assert W.enabled("US") and not W.enabled("KR")
    assert R.late_enabled("us") and not R.late_enabled("KR") and not R.late_enabled("")


def test_cap_trims_the_largest_row_down_to_the_cap():
    # ledger 13 slots: one ticker worth 5 slots = 38.5% -> sell 5 - 4.55 = 0.45 slot from the larger row
    assert W.trim({1: 4, 2: 1}, 13) == (1, Decimal("0.45"))
    # a single row never loses more than 95% of itself
    assert W.trim({7: 1}, 1) == (7, Decimal("0.65"))
    assert W.trim({7: 10}, 1) == (7, Decimal("9.50"))


def test_cap_keeps_a_stock_under_the_cap_or_with_a_small_excess():
    assert W.trim({1: "3.5"}, 10) is None                 # exactly at the cap
    assert W.trim({1: "3.59"}, 10) is None                # excess 0.09 slot
    assert W.trim({1: "3.6"}, 10) == (1, Decimal("0.10"))
    assert W.trim({1: 2, 2: 1}, 10) is None               # 30%


def test_cap_never_trims_on_unknown_inputs():
    for rows, ledger in (({}, 10), ({1: 5}, None), ({1: 5}, 0), ({1: "x"}, 10), ({1: 5}, float("nan")),
                         ({1: float("inf")}, 10), ({1: -5, 2: 0}, 1)):
        assert W.trim(rows, ledger) is None


def test_late_add_level_size_and_leg_stop():
    assert R.late_level("100") == Decimal("120.00")
    assert R.late_step("0.5", 5) == Decimal("0.30")       # a half first buy still adds the full step
    assert R.late_step("1.3", 5) == Decimal("0.2")        # room to 1.5 slots
    assert R.late_step("1.0", "0.12") == Decimal("0.12")  # free slots of the account
    assert R.late_step("1.495", 5) is None and R.late_step("1.0", 0) is None
    assert R.late_stopped(95, 100) and R.late_stopped("94.9", 100) and not R.late_stopped("95.01", 100)
