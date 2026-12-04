"""Evidence gate between a primary entry and a fresh review of a backup."""

from decimal import Decimal, InvalidOperation


def zero_fill_settlement(proof):
    return (isinstance(proof, dict) and proof.get("execution_ids") == []
            and all(proof.get(flag) is True for flag in (
                "flat_confirmed", "orders_terminal", "no_fills_confirmed",
                "executions_complete", "fees_complete", "funding_complete",
            )))


def ordinary_cancel_allows_review(scenario_id, entry_child, settlement):
    """Allow review after the owned ordinary limit settled with no fills.

    The child must come from reconciled order history. The caller still needs
    current flat-account evidence and the regular review to authorize any OPEN.
    """
    if (not scenario_id or not zero_fill_settlement(settlement)
            or settlement.get("scenario_id") != scenario_id):
        return False
    try:
        request = entry_child["request"]
        evidence = entry_child["evidence"]
        order = evidence["order"]
        quantity = Decimal(str(order["cumExecQty"]))
        return (entry_child["scenario_id"] == scenario_id
                and entry_child["kind"] == "entry"
                and entry_child["status"] == "TERMINAL"
                and bool(entry_child["order_id"]) and bool(entry_child["link_id"])
                and order["orderId"] == entry_child["order_id"]
                and order["orderLinkId"] == entry_child["link_id"]
                and order["symbol"] == "BTCUSDT"
                and request["side"] in ("Buy", "Sell")
                and request["side"] == order["side"]
                and request["orderType"] == order["orderType"] == "Limit"
                and request["reduceOnly"] is False and order["reduceOnly"] is False
                and "triggerPrice" not in request
                and order["orderStatus"] == "Cancelled"
                and quantity.is_finite() and quantity == 0
                and evidence["executions"] == [])
    except (KeyError, TypeError, InvalidOperation):
        return False
