from stock_tracking_enhanced_agent import fresh_quote_block_reason_ko


def test_gate_hit_names_the_52_week_reason():
    msg = fresh_quote_block_reason_ko(ValueError(
        "fresh BUY quote gate: price is 74.8% of the 52-week high (< 75%) in moderate_bear"))
    assert "관문에 걸렸습니다" in msg and "52주 최고가의 74.8%" in msg and "75% 이상" in msg
    assert "moderate_bear" not in msg and "받지 못했" not in msg


def test_other_gate_reason_is_kept_and_lookup_failure_differs():
    assert "T2 individual trend gate is hit" in fresh_quote_block_reason_ko(
        ValueError("fresh BUY quote gate: T2 individual trend gate is hit"))
    assert "받지 못했" in fresh_quote_block_reason_ko(ValueError("fresh BUY quote invalid"))
