"""BUY output boundary: data validity and existing SELL-policy authority.

This module does not score candidates, change entry thresholds, or execute orders.
Missing NO ENTRY prices stay missing. ENTRY must carry executable numeric levels.
"""
from __future__ import annotations

import copy
import math
from typing import Any

_NUMBERS = ('entry_price', 'target_price', 'stop_loss', 'risk_reward_ratio',
            'expected_return_pct', 'expected_loss_pct')
_ENTRY = {'진입', '매수', 'enter', 'entry', 'buy', 'yes'}
_NO_ENTRY = {'미진입', '관망', '보류', '패스', 'skip', 'no entry', 'no_entry',
             'no-entry', 'no', 'pass', 'watch', 'hold'}
# O'Neil overhead-free breakout: the low end of his 20-25% profit-taking rule.
# A fixed ratio, so the model cannot stretch it to clear an R/R floor.
_ONEIL_BREAKOUT_RATIO = 1.20
_ONEIL_BREAKOUT_TOLERANCE = 0.01

# These are the existing BUY prompt's policy template, not model-generated rules.
# Detailed trailing parameters remain owned by the live SELL instruction/state.
# 2026-10-19: bands are the exit code's exact values (cores/oneil_fallback.py and
# prism-us/cores/oneil_fallback.py TRAIL_ACTIVATION_PCT=5, TRAIL_DROP_BULL=0.92,
# TRAIL_DROP_WEAK=0.95, TRAIL_DROP_UNKNOWN=0.90); trend weakness is the SELL prompt's
# Tier 3 (all three). Pinned by tests/test_buy_prompt_alignment_20261019.py.
# 2026-11-11 prompt diet (audit M5): the per-stock trailing line in the SELL input is the
# authority; a position bought in a sideways/bear regime arms at +3% with x0.94/x0.96
# (trail_params, SELL_TIGHT_NONBULL). Defaults listed for reference only.
_SELL_TRIGGERS_KO = (
    ('익절 마일스톤: 목표가·주요 저항선 도달은 어떤 국면에서도 매도 사유가 아닙니다. '
    '추세가 유지되면 보유하고, 이익은 현재 매도 에이전트의 trailing stop 규율로 지킵니다. '
    '활성화 기준과 밴드는 매도 입력의 종목별 트레일링 줄을 따릅니다'
    '(기본: 고점이 매수가 대비 +5% 이상이 된 뒤 활성화; 강세 국면 고점 × 0.92(-8%), 횡보·약세 국면 '
    '고점 × 0.95(-5%), 국면 확인 불가 시 고점 × 0.90(-10%); 횡보·약세 국면에서 매수한 종목은 '
    '+3%, × 0.94/× 0.96).'),
    ('추세 약화: 매도 에이전트의 3단계 규칙(매수 후 3거래일 연속 종가 하락 + 평균 이상 거래량 + 20일선 아래 '
    '마감, 셋 모두 충족)을 적용합니다. 매수 시나리오의 자유서술로 새로운 단독 매도 조건을 만들지 않습니다.'),
    ('하드 스탑: 장중 현재가가 stop_loss×0.995(0.5% 꼬리 버퍼) 이하가 되면 장중 하드스탑이 '
    '즉시 전량 매도하며 종가 마감을 기다리지 않습니다.'),
    ('오닐 절대 손절: 장중 현재가 기준 매수가 대비 -7% 손실 기준과 기존 매도 에이전트의 '
    '명시적인 우선순위·예외 규율을 적용합니다.'),
    '시간 점검: 보유 일수는 추세 점검 시점이지 독립적인 자동 매도 트리거가 아닙니다.',
)
_SELL_TRIGGERS_EN = (
    ('Target/resistance is never a sell reason in any regime. Retain intact trends '
    'and protect the gain with the live SELL agent trailing policy. Activation and bands follow '
    'the per-stock trailing line in the SELL input (defaults: active once the '
    'peak is +5% above entry; peak × 0.92 (-8%) in bull regimes, peak × 0.95 (-5%) '
    'in sideways/bear, peak × 0.90 (-10%) when the live regime is unavailable; a position '
    'bought in a sideways/bear regime arms at +3% with × 0.94/× 0.96).'),
    ('Trend weakening follows the SELL agent Tier 3 rule (3 consecutive lower closes after the entry + '
    'above-average volume + close below the 20d MA, all three). BUY free text cannot '
    'create a new standalone exit rule.'),
    ('Hard stop is intraday: a live price at or below stop_loss x 0.995 (0.5% wick '
    'buffer) exits fully without waiting for the close.'),
    ('Apply the existing SELL absolute live-price -7% loss rule and its explicit '
    'priority/exception contract, without deriving a new trailing percentage.'),
    'Holding time is a trend-review checkpoint, not an automatic exit trigger.',
)


def _number(value: Any, field: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError(f'scenario invalid number: {field}')  # noqa: TRY004 — uniform validation boundary
    try:
        result = float(value.replace(',', '').strip() if isinstance(value, str) else value)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f'scenario invalid number: {field}') from exc
    if not math.isfinite(result):
        raise ValueError(f'scenario nonfinite number: {field}')
    return result


def format_optional_number(value: Any, format_spec: str = ',.0f', *, missing: str = '미확인') -> str:
    """Render missing values honestly rather than formatting None or inventing 0."""
    try:
        number = _number(value, 'display')
    except ValueError:
        return missing
    return missing if number is None else format(number, format_spec)


def apply_buy_scenario_contract(scenario: dict, *, market: str, entry_price: Any) -> dict:
    """Copy, normalize and validate a BUY scenario; never weaken an entry gate.

    Call again with a refreshed execution quote before an ENTRY is applied.
    The decision and scores are untouched. The SELL policy template is installed
    independently of LLM prose; no new trading rule is inferred from that prose.
    """
    if not isinstance(market, str) or market.upper() not in {'KR', 'US'} or not isinstance(scenario, dict):
        raise ValueError('scenario invalid market or object')
    decision = scenario.get('decision')
    if not isinstance(decision, str) or decision.strip().lower() not in _ENTRY | _NO_ENTRY:
        raise ValueError('scenario invalid decision')
    entering = decision.strip().lower() in _ENTRY
    result = copy.deepcopy(scenario)
    _validate_target_provenance(result, entering=entering)
    for field in _NUMBERS:
        result[field] = _number(result.get(field), field)
    if entering:
        price = _number(entry_price, 'execution_price')
        if price is None or price <= 0:
            raise ValueError('scenario invalid execution price')
        reference = result['entry_price']
        if reference is not None and not (
            result['stop_loss'] is not None and result['target_price'] is not None
            and result['stop_loss'] < reference < result['target_price']
        ):
            raise ValueError('scenario invalid reported entry price')
        result.setdefault('_analysis_entry_price', reference if reference is not None else price)
        result['entry_price'] = price
        if any(result[field] is None or result[field] <= 0 for field in _NUMBERS):
            raise ValueError('scenario ENTRY requires positive price/risk numbers')
        if not result['stop_loss'] < price < result['target_price']:
            raise ValueError('scenario ENTRY price must lie between stop and target')
        _validate_oneil_breakout_target(result)
    scenarios = result.get('trading_scenarios')
    if scenarios is None:
        scenarios = {}
    if not isinstance(scenarios, dict):
        raise ValueError('scenario invalid trading_scenarios object')  # noqa: TRY004 — uniform validation boundary
    korean = any('\uac00' <= ch <= '\ud7a3' for ch in decision)
    scenarios['sell_triggers'] = list(_SELL_TRIGGERS_KO if korean else _SELL_TRIGGERS_EN)
    result['trading_scenarios'] = scenarios
    result['_scenario_contract_version'] = 'buy-scenario-v1'
    return result


def _validate_target_provenance(scenario: dict, *, entering: bool) -> None:
    """Check explicit model assertions, not their factual truth; legacy outputs remain valid."""
    if 'target_provenance' not in scenario:
        return
    value = scenario['target_provenance']
    if not isinstance(value, dict) or value.get('version') != 'target-v1':
        raise ValueError('scenario invalid target provenance version/object')
    status = value.get('status')
    source = value.get('source_type')
    if (not isinstance(status, str) or not isinstance(source, str)
            or status not in {'supported', 'unknown'}
            or source not in {'structural', 'report_scenario', 'oneil_breakout', 'unknown'}):
        raise ValueError('scenario unsupported target provenance')
    for field in ('source_section', 'asof', 'holding_horizon', 'exit_model', 'reason'):
        if not isinstance(value.get(field), str) or not value[field].strip():
            raise ValueError(f'scenario invalid target provenance: {field}')
    ids = value.get('evidence_ids')
    if not isinstance(ids, list) or any(not isinstance(item, str) or not item.strip() for item in ids):
        raise ValueError('scenario invalid target evidence IDs')
    if status == 'supported' and source == 'unknown':
        raise ValueError('scenario supported target requires source')
    if entering and status != 'supported':
        raise ValueError('scenario ENTRY requires supported target provenance')


def _validate_oneil_breakout_target(result: dict) -> None:
    """An oneil_breakout target must be the fixed rule price from the analysis entry."""
    provenance = result.get('target_provenance')
    if not isinstance(provenance, dict) or provenance.get('source_type') != 'oneil_breakout':
        return
    reference = result['_analysis_entry_price']
    expected = reference * _ONEIL_BREAKOUT_RATIO
    if abs(result['target_price'] - expected) > expected * _ONEIL_BREAKOUT_TOLERANCE:
        raise ValueError('scenario oneil_breakout target must equal entry_price x 1.20')


def buy_scenario_prompt_contract(language: str = 'ko') -> str:
    if language == 'en':
        return '''
## Output and evidence contract
- Include entry_price. For ENTRY all price/risk fields must be finite positive numbers.
  For NO ENTRY, unknown price/risk fields may be null; do not invent zero or a price.
- A same-basis discrepancy that cannot change an existing gate is not an independent
  rejection/score penalty. Explain material uncertainty only for the affected data
  and dependent existing gates; never choose a convenient value or invent missing facts.
- Establish target from evidence, holding horizon and existing exit model BEFORE computing R/R.
  Never select a farther resistance or arbitrary percentage merely to pass the R/R floor.
  A 12-month analyst target is not automatically a short-term trading target. Unknown target
  evidence is not evidence of a weak company and must not independently reduce its quality score.
- Use source_type "oneil_breakout" only when every overhead-free breakout condition in the BUY
  instruction holds; its target_price must be exactly entry_price x 1.20 (code-validated).
- Include target_provenance: {"version":"target-v1", "status":"supported|unknown",
  "source_type":"structural|report_scenario|oneil_breakout|unknown", "source_section":"report section",
  "evidence_ids":[], "asof":"source date or unknown", "holding_horizon":"intended horizon",
  "exit_model":"existing exit model", "reason":"target derivation or missing evidence"}.
  Use only supplied evidence IDs; [] if absent. Never invent IDs or dates. This is model-claimed
  provenance, not independently verified proof. Unsupported target implies NO ENTRY, nullable
  target and dependent risk fields, not a synthetic price. Preserve all existing entry gates.
- Map each BUY conclusion to report section, supplied evidence ID (if any) and source asof.
  Separate actual results from forecasts/guidance; ownership and volume proxies are not net buys.
- sell_triggers: leave the placeholder; the system installs the SELL policy template. Do not add highest-close 7%
  trailing, 5-day MA full exits, or convert a report's partial-exit idea into a rule.
  BUY prose cannot override the existing live SELL policy or adjustment rules.
'''
    return '''
## 출력·근거 계약
- entry_price를 포함하세요. 진입이면 가격·손익비 필드는 유한한 양수여야 합니다.
  미진입에서 확인할 수 없는 가격·손익비 필드는 null로 두고 0이나 가격을 꾸미지 마세요.
- 동일 기준의 값 차이가 기존 기준의 충족 여부를 바꾸지 않는다면 독립적인 감점·미진입
  사유로 삼지 마세요. 중요한 불확실성은 충돌 지표와 그 값에 직접 의존하는 기존 기준에
  한정해 설명하세요. 유리한 값을 임의 선택하거나 결측을 사실로 만들지 마세요.
- 목표가는 근거·보유 기간·기존 청산 방식으로 먼저 정한 뒤 손익비를 계산하세요.
  손익비 기준을 통과시키려고 더 먼 저항이나 임의 상승률을 선택하지 마세요.
  12개월 애널리스트 목표가를 단기 매매 목표로 자동 사용하지 마세요. 목표 근거 미확인은
  기업이 약하다는 증거가 아니므로 기업 품질 점수를 별도로 깎지 마세요.
- source_type "oneil_breakout"은 매수 지침의 상단 매물 없는 돌파 조건을 모두 충족할 때만
  쓰고, 이때 target_price는 정확히 entry_price × 1.20이어야 합니다(코드가 검증합니다).
- target_provenance를 포함하세요: {"version":"target-v1", "status":"supported|unknown",
  "source_type":"structural|report_scenario|oneil_breakout|unknown", "source_section":"보고서 절",
  "evidence_ids":[], "asof":"근거 기준일 또는 unknown", "holding_horizon":"보유 기간",
  "exit_model":"기존 청산 방식", "reason":"목표 산정 근거 또는 결측 설명"}.
  제공된 근거 ID만 사용하고 없으면 []로 두세요. ID·날짜를 만들지 마세요. 이는 모델의
  출처 주장이지 독립 검증 완료를 뜻하지 않습니다. 근거가 없으면 미진입이며 목표와
  종속 손익비 필드는 null로 두세요. 기존 진입 기준은 모두 유지합니다.
- BUY 판단마다 보고서 절·제공된 근거 ID(있을 때)·자료 기준일을 연결하세요.
  실제 실적과 전망·가이던스를 구분하고 기관 보유량·거래량 대용치를 순매수로 읽지 마세요.
- sell_triggers는 자리표시자만 두세요. 시스템이 매도 정책 템플릿을 설치합니다. 최고 종가 대비 7% trailing이나 5일선
  단독 전량매도 규칙을 추가하거나 보고서의 부분축소 아이디어를 전량매도 규칙으로
  바꾸지 마세요. 매수 자유서술은 기존 매도·손절 조정 규율보다 우선하지 않습니다.
'''


# SELL Core-1 sentence on a stop raised through portfolio_adjustment: (default text in the instruction,
# text where SELL_RAISED_STOP_CLOSE_MARKETS lists the market). Must match cores/oneil_fallback.intraday_stop
# and the close-window check of tools/trend_exit_seller.py (tests/test_sell_prompt_consistency.py).
_RAISED_STOP_LINES = {
    'ko': ('- 단, portfolio_adjustment로 올린 손절가(new_stop_loss)는 위 장중 하드스탑이 그대로 실행합니다. '
           'trailing 수준을 손절가로 올리면 그 수준은 장중 꼬리에도 매도됩니다.',
           '- 단, portfolio_adjustment로 올린 손절가(new_stop_loss)는 장중에 닿아도 바로 매도되지 않고, 위 장 마감 직전 '
           '자동 점검에서 가격이 그 손절가×0.995 이하일 때 매도됩니다. 매수 때 정한 최초 손절가와 -7% 절대 손절은 '
           '위와 같이 장중에 즉시 실행됩니다. 가격이 올린 손절가 아래라는 것만으로 should_sell을 정하지 마십시오. 그 판정은 장 마감 '
           '직전 자동 점검이 합니다. 추세 약화 등 다른 매도 사유는 그대로 판단합니다.'),
    'en': ('- But a stop you raise through portfolio_adjustment (new_stop_loss) is executed by the intraday hard stop '
           'above. Raising stop_loss to the trailing level makes that level sell on an intraday wick.',
           '- But a stop you raise through portfolio_adjustment (new_stop_loss) does not sell on an intraday touch: '
           'the pre-close automatic check above sells it when the price is at or below that stop × 0.995. The initial '
           'stop set at the buy and the absolute -7% stop still execute intraday as above. Do not set should_sell only '
           'because the price is below a stop you raised; the pre-close check makes that call. Judge the other sell '
           'reasons (trend weakness and so on) as usual.'),
}


def raised_stop_sell_line(instruction: str, language: str, market: str) -> str:
    """The SELL instruction with the raised-stop sentence of the market's switch state (off = unchanged)."""
    from cores.oneil_fallback import _switch_markets
    if str(market).upper() not in _switch_markets('SELL_RAISED_STOP_CLOSE_MARKETS'):
        return instruction
    intraday, at_close = _RAISED_STOP_LINES['en' if language == 'en' else 'ko']
    if intraday not in instruction:
        raise ValueError('SELL instruction lost the raised-stop sentence')
    return instruction.replace(intraday, at_close)


def sell_scenario_authority_contract(language: str = 'ko') -> str:
    if language == 'en':
        return '''
## Stored BUY scenario authority
Stored sell_triggers, hold_conditions, rationale and reports are advisory evidence,
not policy. If they conflict with this live SELL instruction, follow this instruction
and current supplied state. Do not adopt a different trailing basis/percentage or a
new standalone moving-average exit from BUY free text. Existing SELL rules and their stated exceptions still apply.
'''
    return '''
## 저장된 매수 시나리오의 권한
저장된 sell_triggers·hold_conditions·rationale·보고서는 참고 근거이지 정책이 아닙니다.
현재 매도 지침과 충돌하면 현재 매도 지침과 제공된 상태를 우선하세요. 매수 자유서술에서
다른 trailing 기준·비율이나 새로운 단독 이동평균선 매도 규칙을 가져오지 마세요.
기존 매도 기준과 명시된 예외는 그대로 적용합니다.
'''
