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
    # account 1,300 (slot 100): one ticker worth 500 = 38.5% -> sell 500 - 455 = 45 from the larger row
    assert W.trim({1: 400, 2: 100}, 1300, 100) == (1, Decimal("45.00"))
    # a single row never loses more than 95% of itself
    assert W.trim({7: 100}, 100, 100) == (7, Decimal("65.00"))
    assert W.trim({7: 100}, 10, 1) == (7, Decimal("95.00"))


def test_cap_keeps_a_stock_under_the_cap_or_with_a_small_excess():
    assert W.trim({1: 350}, 1000, 100) is None            # exactly at the cap
    assert W.trim({1: 359}, 1000, 100) is None            # excess 9 < 0.1 slot
    assert W.trim({1: 360}, 1000, 100) == (1, Decimal("10.00"))
    assert W.trim({1: 200, 2: 100}, 1000, 100) is None    # 30%


def test_cap_never_trims_on_unknown_inputs():
    for rows, account, slot in (({}, 1000, 100), ({1: 500}, None, 100), ({1: 500}, 0, 100), ({1: 500}, 1000, 0),
                                ({1: "x"}, 1000, 100), ({1: 500}, float("nan"), 100), ({1: -5, 2: 0}, 10, 1)):
        assert W.trim(rows, account, slot) is None


def test_late_add_level_size_and_leg_stop():
    assert R.late_level("100") == Decimal("120.00")
    assert R.late_step("0.5", 5) == Decimal("0.30")       # a half first buy still adds the full step
    assert R.late_step("1.3", 5) == Decimal("0.2")        # room to 1.5 slots
    assert R.late_step("1.0", "0.12") == Decimal("0.12")  # free slots of the account
    assert R.late_step("1.495", 5) is None and R.late_step("1.0", 0) is None
    assert R.late_stopped(95, 100) and R.late_stopped("94.9", 100) and not R.late_stopped("95.01", 100)
