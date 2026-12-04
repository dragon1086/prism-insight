import pytest

from core.scenario_entry_priority import ordinary_cancel_allows_review


@pytest.mark.parametrize("case", [
    "confirmed", "missing_child", "unknown", "partial", "late_fill", "wrong_order",
    "wrong_link", "wrong_scenario", "conditional", "reduce_only", "funding_missing",
    "position_open", "expired_without_exchange_cancel",
])
def test_ordinary_backup_review_requires_exact_cancel_and_settlement(case):
    scenario_id = "original"
    settlement = dict.fromkeys((
        "flat_confirmed", "orders_terminal", "no_fills_confirmed",
        "executions_complete", "fees_complete", "funding_complete",
    ), True)
    settlement.update(scenario_id=scenario_id, execution_ids=[])
    request = dict(orderType="Limit", side="Sell", reduceOnly=False)
    order = dict(request, orderId="order", orderLinkId="link", symbol="BTCUSDT",
                 orderStatus="Cancelled", cumExecQty="0")
    child = dict(scenario_id=scenario_id, kind="entry", status="TERMINAL",
                 order_id="order", link_id="link", request=request,
                 evidence=dict(order=order, executions=[]))

    if case == "missing_child":
        child = None
    elif case == "unknown":
        child["status"] = "UNKNOWN"
    elif case == "partial":
        order["cumExecQty"] = "0.001"
    elif case == "late_fill":
        child["evidence"]["executions"] = [{"execId": "late"}]
    elif case == "wrong_order":
        order["orderId"] = "foreign"
    elif case == "wrong_link":
        order["orderLinkId"] = "foreign"
    elif case == "wrong_scenario":
        settlement["scenario_id"] = "foreign"
    elif case == "conditional":
        request["triggerPrice"] = "60001"
    elif case == "reduce_only":
        order["reduceOnly"] = True
    elif case == "funding_missing":
        del settlement["funding_complete"]
    elif case == "position_open":
        settlement["flat_confirmed"] = False
    elif case == "expired_without_exchange_cancel":
        order["orderStatus"] = "New"

    assert ordinary_cancel_allows_review(scenario_id, child, settlement) is (case == "confirmed")
