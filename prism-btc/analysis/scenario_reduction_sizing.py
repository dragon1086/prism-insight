"""Order-free sizing study downstream of an unmodified DRAFT and SELECT.

A recommendation is never a wire proposal or execution authorization. The
original selected action and its validated amount remain the only live plan.
"""
from decimal import Decimal
import json
import math

from core.llm_scenario import _reduce_plan
from core.scenario_opposed_entry import _confirmed
from live.scenario_calculated_review import receipt_hash
from live.scenario_demo_policy import CALCULATED_REVIEW_MODE, PREPARED_REACTION_ROOM_ENABLED
from live.scenario_review_guard import guard_review

HALF_HOUR = 1_800_000


def _number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("missing_sizing_number")
    return Decimal(str(value))


def _path(snapshot, context, fresh):
    """Only the first, still intact lot with both mark and close adverse."""
    thesis = context['entry_thesis']
    if (snapshot.get('valid') is not True or context['revision'] != 1 or fresh['side'] != context['side']
            or thesis['status'] != 'VERIFIED' or thesis['side'] != context['side']
            or thesis['additional_entry_fills'] != 0 or thesis['first_fill_at'] != thesis['latest_entry_fill_at']
            or fresh.get('management_quarantine') or fresh.get('management_quarantine_block')
            or fresh.get('unknown_intents') is not False or fresh.get('entry_goal_untrusted')):
        return None
    for key in ('status', 'side', 'additional_entry_fills', 'first_fill_at', 'latest_entry_fill_at',
                'initial_filled_quantity', 'initial_fill_average', 'initial_hard_stop'):
        if thesis[key] != fresh['entry_thesis'][key]:
            return None
    position, = fresh['positions']
    side = {'LONG': 1, 'SHORT': -1}[fresh['side']]
    average = _number(position['price'])
    if (position['quantity'] != thesis['initial_filled_quantity'] or average <= 0
            or _number(thesis['initial_fill_average']) != average
            or thesis['initial_hard_stop'] != fresh['previous_hard_stop']
            or any(_number(c['mark_price']) <= 0 for c in (context, fresh))
            or any(side * (_number(c['mark_price']) - average) >= 0 for c in (context, fresh))):
        return None
    fill = int(_number(thesis['first_fill_at']) * 1000)
    count = snapshot['as_of_ms'] // HALF_HOUR - fill // HALF_HOUR
    if fill <= 0 or not 0 < count < len(snapshot['timeframes']['30m']['ma_path']['confirmed_points']):
        return None
    h = _confirmed(snapshot, '1h', 2 * HALF_HOUR, 2)
    m = _confirmed(snapshot, '30m', HALF_HOUR, int(count) + 1)
    hour = next(b for b in h if b['close_time_ms'] == fill // (2 * HALF_HOUR) * (2 * HALF_HOUR))
    for point in h + m:
        if not 0 < _number(point['low']) <= _number(point['close']) <= _number(point['high']):
            return None
    edge = 'high' if side == 1 else 'low'
    close = _number(m[-1]['close'])
    if (side * (_number(h[-1]['close']) - _number(hour[edge])) > 0
            or not _number(m[0]['low']) <= close <= _number(m[0]['high'])
            or side * (close - average) >= 0):
        return None
    crossed = any(side * (_number(b['close']) - _number(m[0][edge])) > 0 for b in m[1:])
    return dict(phase='returned_inside' if crossed else 'no_close_beyond',
                hourly_edge=hour[edge], hourly_closes=[b['close'] for b in h],
                new_hour_close=h[-1]['close_time_ms'] > fill,
                half_hour_edge=m[0][edge], half_hour_closes=[b['close'] for b in m[1:]])


def _outcomes(plan, fresh, cost):
    """Close the reduced lot at mark and stress the remainder at two common prices."""
    sign = {'LONG': 1, 'SHORT': -1}[fresh['side']]
    price = _number(fresh['positions'][0]['price'])
    mark = _number(fresh['mark_price'])
    stop = _number(fresh['previous_hard_stop'])
    if min(mark, stop) <= 0 or sign * (mark-stop) <= 0:
        raise ValueError('invalid_stop_or_mark')
    cut = _number(plan['requested_quantity'])
    left = _number(plan['target_remainder'])
    booked = _number(fresh['recorded_scenario_net'])

    def leg(qty, exit_price):
        return qty * (sign * (exit_price - price) - cost * exit_price)

    subtotal = booked + leg(cut, mark)
    return dict(**plan, at_stop=float(subtotal + leg(left, stop)),
                at_entry_recovery=float(subtotal + leg(left, price)))


def compare(envelope, fresh, *, original_fraction, larger_fraction, exit_cost_rate):
    """Replay and validate the original decision before testing any alternate size.

    Invalid evidence fails the review. Inapplicable decisions return None.
    Fractions and a per-exit notional cost assumption are explicit research inputs.
    """
    inputs = envelope['inputs']
    snapshot, context = inputs['snapshot'], inputs['context']
    checked = guard_review(snapshot, context, inputs['contract'], envelope, fresh,
                           bindings=inputs['bindings'], research_mode=CALCULATED_REVIEW_MODE,
                           prepared_reaction_room_enabled=PREPARED_REACTION_ROOM_ENABLED)
    base = checked['validated']
    if base['action'] != 'REDUCE' or base['reduce_fraction'] != original_fraction:
        return None
    if not 0 < _number(original_fraction) < _number(larger_fraction) < 1:
        raise ValueError('invalid_size_comparison')
    cost = _number(exit_cost_rate)
    if not 0 <= cost < 1:
        raise ValueError('invalid_exit_cost')
    try:
        path = _path(snapshot, context, fresh)
        if not path or context.get('recorded_scenario_net') != fresh.get('recorded_scenario_net'):
            return None
        original = base['reduce_plan']
        larger = _reduce_plan(larger_fraction, fresh)
        if larger['requested_quantity'] <= original['requested_quantity']:
            return None
        sizes = [_outcomes(plan, fresh, cost) for plan in (original, larger)]
    except (KeyError, TypeError, StopIteration, ValueError, ArithmeticError, AttributeError):
        return None
    facts = dict(side=fresh['side'], path=path, mark=fresh['mark_price'],
                 entry=fresh['positions'][0]['price'], stop=fresh['previous_hard_stop'],
                 exit_cost_rate=exit_cost_rate, assumed_fill='MARK_THEN_STOP_OR_ENTRY_RECOVERY',
                 actual_future_funding=None, actual_fills=None)
    options = []
    for fraction, size in zip((original_fraction, larger_fraction), sizes):
        item = dict(fraction=fraction, **size)
        options.append(dict(**item, token=receipt_hash([checked['receipt']['sha256'], facts, item])))
    # These are mutually exclusive stress illustrations, never quantities to add together.
    return dict(facts=facts, options=options, execution_authorized=False, orders_submitted=0)


def size_request(comparison):
    """A standalone research question with no action or unrestricted amount field."""
    tokens = [item['token'] for item in comparison['options']]
    return dict(
        system_prompt=(
            "Order-free BTC sizing review. REDUCE has already been selected. Choose only a size token. "
            "The first option preserves the original size. Keep it if evidence for a larger reduction "
            "is insufficient. Weigh loss at the stop against lost recovery upside. The scenarios assume "
            "fills and fixed costs, not probabilities. Explain your choice briefly in Korean."
        ),
        user_prompt=json.dumps(comparison, sort_keys=True, allow_nan=False, separators=(',', ':')),
        response_schema=dict(type='object', additionalProperties=False, required=['size_token', 'reason'],
                             properties=dict(size_token=dict(type='string', enum=tokens),
                                             reason=dict(type='string'))))


def recommend(envelope, fresh, *, selection=None, **settings):
    """Accept only a bound size token. Abstention cannot cancel the original reduction."""
    comparison = compare(envelope, fresh, **settings)
    if comparison is None:
        return None
    original, larger = comparison['options']
    selected = original
    if (isinstance(selection, dict) and set(selection) == {'size_token', 'reason'}
            and isinstance(selection['reason'], str) and selection['reason'].strip()
            and selection['size_token'] == larger['token']):
        selected = larger
    return dict(action='REDUCE', original_fraction=original['fraction'],
                proposed_fraction=selected['fraction'], proposed_quantity=selected['requested_quantity'],
                target_remainder=selected['target_remainder'], execution_authorized=False, orders_submitted=0)


def main():
    """Read {envelope, fresh, settings[, selection]} as JSON from standard input."""
    import sys

    packet = json.load(sys.stdin)
    args = packet['envelope'], packet['fresh']
    settings = packet['settings']
    if 'selection' in packet:
        result = recommend(*args, selection=packet['selection'], **settings)
    else:
        comparison = compare(*args, **settings)
        result = size_request(comparison) if comparison is not None else None
    print(json.dumps(result, allow_nan=False, sort_keys=True))


if __name__ == '__main__':
    main()
