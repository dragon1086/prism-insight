# PRISM-INSIGHT v2.27.0 — 속기 쉬운 장에서 쉬기 · 52주 신고가 다시 타기 · 한국 15칸 계좌 · 시장별 수익 보호선 · ETF 봇

> **발행일**: 2026-12-20
> **범위**: `v2.26.0` (`88111caf`) → `1c60708c` · 커밋 **274개** / 병합 PR **99개** / PR 없는 직접 커밋 **21개**
> **규모**: 파일 **267개**, **+20,024 / −1,246줄** · 2026-11-27–2026-12-19 KST
> **집계 기준**: 이 릴리즈 문서·감사 자료 작성 커밋은 위 통계에서 뺍니다. 새 태그에는 이 문서도 들어갑니다.

## 한눈에 보기

이전 정식 릴리즈는 **v2.26.0(태그 `88111caf`, 11/27)**입니다. 이번 버전은 그 뒤 3주 동안 들어간 변경 274개를 오래된 순서부터
하나씩 보고 작업 단위로 묶었습니다. 최근 변경이라고 더 크게 쓰지 않았습니다. 11월 말에는 시장별 수익 보호선과 인버스 레인 칸 통합이,
12/3~12/9에는 "속기 쉬운 장"에서 첫 매수를 쉬거나 줄이는 관문 여러 개와 52주 신고가 다시 타기가, 12/11 이후에는 한국 계좌 칸 재설계와
기록·백업 정비가 들어갔습니다.

- **속기 쉬운 장에서 첫 매수 쉬기·줄이기(실전)**: 강세장 직후 횡보로 바뀐 날(KR·US, 12/3), 한국 "좁은 강세"(종목 참여 폭이 좁은 강세, 12/6),
  미국 "늦은 강세"(S&P500이 200일선보다 8.8% 넘게 위, 12/12 기준 변경), 미국 "약세장 속 반등"(200일선이 아직 내려가는데 강세로 분류된 날, 12/9),
  미국 "오래 이어지는 약세"(내려가는 200일선 아래 40세션 + 1년 신저가, 12/12)에서 **정규 첫 매수**를 쉽니다. 미국은 정규 첫 매수를 원래의
  절반으로 시작하고(12/3), 내려가는 200일선 아래에서는 거기서 다시 절반으로 줄입니다(12/6). 증액·보유·매도는 그대로입니다.
- **52주 신고가 다시 타기(실전)**: 한국 손절 종목은 다시 사는 신호를 "종가로 52주 신고가를 다시 넘는 첫날(전 거래일 강세일 때만)"로 바꿨습니다(12/7).
  미국은 20일선 회복 신호에 신고가 신호를 더했습니다(12/9). 같은 종목이 또 손절되면 감시를 새로 엽니다(KR·US, 12/14~15).
- **한국 계좌 칸 재설계(실전)**: 한국 계좌 돈을 **15칸**(1칸 = 운용액의 1/15)으로 나누고, 종목 수 기준을 20으로 올렸습니다(12/14, `15:20`).
  코스피 시가총액 1~2위 종목은 정규 첫 매수를 2배로 사고 종목당 상한이 2칸이 됩니다(12/6, 위험 한도 변경, 사용자 승인).
- **매도·보유(실전)**: 수익 보호선을 시장별로 다르게 잡습니다. 한국은 진입 뒤 고점을 그날 장중 고가로 올리고 강세장 보호 폭을 넓혔고,
  미국은 강세가 아닌 장의 보호 폭을 넓혔습니다(11/28). 장기 보유 승격 자리(한국 0·미국 제한 없음)와 단계적 신뢰 조건(한국 20일·+10%, 미국 30일·+20%)을
  시장별로 정합니다. 미국은 보유 점검이 올린 손절선을 장중 터치가 아니라 장 마감 직전 점검에서만 판단합니다(12/15).
- **증액**: 미국 보유 종목에 강세장 계단식 증액 레일을 AI 증액 계획 옆에 붙였습니다(12/3). 강세장에서 52주 고가 추격 한도를 넘은 돌파 매수는
  추격 한도 조건을 빼되 첫 비중을 절반으로 시작합니다(12/2).
- **스크리닝**: 역발상 가치주 트리거를 끄고 매수 지시문의 해당 문장도 뺐습니다(12/5). "시총 대비 자금 유입" 트리거는 금액이 아니라 비율로 줄을 세우고
  하락한 날은 뺍니다(12/9). 리포트의 분산일 숫자를 매수 관문이 보는 값과 맞췄습니다(11/28).
- **인버스 ETF 레인**: 전용 1칸 대신 주식 계좌의 칸을 함께 씁니다(한국·미국, 운영 켜짐). 실계좌 동작은 유지보수 방에 알립니다(12/17).
- **ETF 보고서·/etf 질문 응답기(새로 생김)**: `/report`·`/us_report`가 ETF·ETN도 기업 보고서와 같은 양식으로 씁니다. `/etf`는 한국·미국 ETF 질문에
  자료를 근거로 답하고 매수 판단은 하지 않습니다(12/9).
- **기록·운영**: 매도 체결 확정 기록, 스크리닝 입력 저장(재현용), 호가 잔량 기록기, 가상 대형 계좌 장부(가상 기록만)를 넣었습니다. 야간 DB 백업을
  블록 스토리지로 옮기며 생긴 지연을 고쳤습니다. 나스닥 200일·1000일선 구간 알림(정보용)이 생겼습니다.
- **BTC 데모**: 비병합 커밋으로는 이번에도 큰 묶음입니다. 확정 종가 기준 보유 보호, 감축 크기 검토 분리, 감축 뒤 잔량 보호, 돌파 진입 크기 상한,
  재생·백테스트 시각 경계 보강이 들어갔습니다. 모두 Bybit 데모이며 실자금 변경과 수익성 입증은 없습니다.
- **연구·하네스**: 92~109차 연구 기록이 쌓였습니다. 하네스에는 "판정은 본 연구 엔진으로만", "백테스트 신뢰도를 결과와 함께", "매매 규칙은 시장별로 설계·판정"을
  넣었습니다.

## 이전 → 지금: 달라진 동작 (날짜순)

병합 날짜(UTC) 순서입니다. BTC 데모 변경은 같은 기간 여러 건을 한 줄로 묶었습니다.

| 병합일(UTC) | 영역 | 이전 (v2.26.0) | 지금 (v2.27.0) |
|---|---|---|---|
| 11-27 | 봇 `/evaluate` | 일반 AI 판단, 보유 0개월이면 보호선 없음 | 본 매매 로직의 국면·추세·매도 기준 계산값으로 판단, 손절가·보호선을 가격으로 안내 (#1434, #1438) |
| 11-27 | 한국 장 마감 뒤 작업 | KIS 일봉이 확정되기 전에 읽을 수 있음 | 확정 일봉을 기다림 (#1437), 미국 과거 수급 대체 테스트는 NYSE 거래일 기준 (#1435) |
| 11-27 | **수익 보호선** | 모든 시장 같은 폭, 진입 뒤 고점은 점검 시점 가격 | 한국: 고점을 그날 장중 고가로, 강세장 폭 ×0.92→×0.90. 미국: 그 외 장 폭 ×0.95→×0.93 (#1439) |
| 11-28 | 리포트 분산일 | 리포트와 매수 관문의 분산일 계산이 달랐음(미국은 S&P500만) | 관문과 같은 계산으로 통일, 일봉에 지수 고가·저가 추가 (#1422) |
| 11-28 | 연구 기준선 | 없음 | 책의 시장 방향 모델을 오프라인 비교 기준으로(운영 영향 없음) (#1423) |
| 11-29 | **인버스 레인 칸** | 레인 전용 1칸(미국은 1칸을 3등분) | 주식 계좌 칸을 함께 씀(한국 종목당·미국 업종당), 미국 지정가 여유 +2%→+10% (#1441, #1442) |
| 11-29 | 장기 보유 승격 자리 | 시장당 2종목 | 시장별 스위치, 운영 값 한국 0·미국 99 (#1444) |
| 11-29 | 주간 리포트·감시 | 미국 후보 130종목 중 52종목 최고가 누락, 조기 폐장 날 오경보 | 조회 상한 250, 조기 폐장이면 경보 건너뜀 (#1443) |
| 12-02 | 매수·매도 예비 모델 | 예비 모델 구버전 | gpt-6.1-sol, 이후 gpt-6.2-sol 허용 (#1448, #1455) |
| 12-02 | **강세장 돌파 목표** | 추격 한도를 넘으면 돌파 목표 불가 | 강한·보통 강세장에서는 추격 한도 조건을 빼고, 그 경로의 첫 비중은 절반 (#1451) |
| 12-03 | **미국 증액 레일** | AI 증액 계획만 | 첫 체결가 대비 계단 상승 + 전날 강세면 다음 날 마감 단계에서 증액(AI 계획은 그대로) (#1452) |
| 12-03 | **강세 뒤 횡보** | 첫 매수 허용 | 강세장 직후 시작된 횡보에서는 정규 첫 매수 쉼(KR·US) (#1453) |
| 12-03 | **미국 첫 비중** | 초분할 첫 비중 그대로 | 정규 첫 매수는 절반으로 시작 (#1454) |
| 12-03 | 한국 미체결 추격 | 정규장 밖에서도 시도 | 정규장 밖이면 건너뜀 (#1456) |
| 12-05 | 매수 지시문 | 늘 "모름"인 거래대금 순위 줄, 업종 주도주는 모멘텀 약해도 고려 | 순위 줄 삭제, 업종 순풍은 +1 확인으로만(모멘텀 조건 유지) (#1463) |
| 12-05 | **역발상 가치주 트리거** | 한국·미국 스크리닝에서 호출 | 호출 중지, 매수 지시문에서도 삭제 (#1465) |
| 12-06 | 기록 도구 | 매도 체결가 확정 기록 없음, 호가 잔량·대형 계좌 체결 추정 없음 | 매도 체결 확정 기록, 호가 잔량 기록기, 가상 대형 계좌 장부(가상 기록만) (#1470, #1471, #1472) |
| 12-06 | **속기 쉬운 강세** | 강세 분류 날 첫 매수 허용 | 한국 좁은 강세·미국 늦은 강세에서 정규 첫 매수 쉼 (#1473) |
| 12-06 | **코스피 1~2위** | 다른 종목과 같은 첫 비중, 종목 상한 1칸 | 정규 첫 매수 2배, 종목 상한 2칸 (#1474) |
| 12-06 | **미국 긴 약세** | 첫 비중 그대로 | 내려가는 200일선 아래면 정규 첫 매수 절반 (#1475) |
| 12-07 | **한국 재진입 신호** | 기준 가격 복귀형, 60거래일 감시 | 종가 52주 신고가 첫날 + 전날 강세일 때만, 120거래일 감시 (#1476) |
| 12-09 | 시총 대비 자금 유입 | 점수의 30%가 거래대금 금액이라 초대형주가 위로 | 비율 70 + 등락 30, 하락한 날 제외 (#1480) |
| 12-09 | **미국 약세장 속 반등** | 강세 라벨이면 첫 매수 | S&P500 200일선이 내려가는 중이면 정규 첫 매수 쉼 (#1479) |
| 12-09 | **미국 재진입** | 20일선 회복 신호만 | 52주 신고가 신호 감시를 하나 더 (#1483) |
| 12-09 | ETF | ETF 보고서·질문 응답 없음 | `/report`·`/us_report` ETF 보고서, `/etf` 질문 응답기, SEC 보유 종목 읽기 보강 (#1481, #1482, #1484–#1489) |
| 12-11~13 | 야간 DB 백업 | 느린 저장소에서 시간 초과·재시작, 두 곳에 보관 | 읽기 스냅샷 고정, 무작위 읽기 검사는 기본 디스크에서, 블록 스토리지 한 곳, 예약 스냅샷 경합 감소 (#1494–#1496, #1498, #1507) |
| 12-12 | 스크리닝 입력 | 배치가 순위를 매긴 시장 자료를 버림 | 날짜·모드별 저장, 원장과 같은 실행 번호 (#1497, #1502) |
| 12-12 | **미국 오래 이어지는 약세** | 없음 | 정규 첫 매수·재진입 쉼, 늦은 강세 기준을 "200일선 대비 8.8% 초과"로 변경 (#1501) |
| 12-14 | 매수 보류 알림 | 사유와 관계없이 "가격 조회 또는 재검증 실패" | 실제 막힌 관문과 사유를 표시 (#1510) |
| 12-14 | **한국 계좌 칸** | 10칸·10종목 | 스위치 `KR_ACCOUNT_SLOTS`, 운영 값 15칸·종목 기준 20 (#1511) |
| 12-14~15 | **손절마다 재진입 감시** | 앞선 감시가 살아 있으면 새 손절은 감시 안 함 | 손절마다 신고가 감시를 새로 엶(KR·US) (#1512, #1516) |
| 12-15 | 포트폴리오 메시지·누적 수익 | "현재 보유 n/20개"가 20칸으로 읽힘, 15칸 매수를 1.5배로 셈 | 돈 칸과 최대 종목 수를 따로 표시, 계좌 비중대로 셈 (#1515, #1517) |
| 12-15 | **단계적 신뢰 조건** | 20거래일·+15% | 시장별: 한국 20일·+10%, 미국 30일·+20% (#1518) |
| 12-15 | **올린 손절선** | 장중 터치로 매도 | 미국: 보유 점검이 올린 손절선은 마감 직전 점검에서만 판단(최초 손절선·−7%는 장중 그대로) (#1520) |
| 12-15 | 미국 달력·상태 도구 | 연말 다음 날·조기 폐장을 단순 달력으로 | NYSE 달력, 상태 도구가 옛 cron 이름도 인식 (#1519, #1522) |
| 12-16 | 나스닥 구간 알림 | 없음 | QQQ 200일선·±15%·1000일선 구간이 바뀌면 유지보수 방에 알림(정보용) (#1526) |
| 12-17 | 인버스·미국 예약 주문 | 실계좌 동작 알림 없음, 거래소 코드 불일치로 예약 주문 거절 | 유지보수 방 알림, 잔고 대조에서 레인 ETF 제외, 거래소 코드 변환 (#1527–#1529) |
| 12-17 | 번역 PDF | 일본어 번역 PDF가 300초에서 잘림 | 시간 늘림 (#1530) |
| 12-18 | 한국 전일 시세 | 장 시작 뒤 13~15분 걸리는 첫 조회 | 장 전 미리 채움, 기한 1500초, 호가 기록에 스크리닝 대상 종목 포함 (#1531–#1533) |
| 11-27~12-19 | BTC 데모 | (아래 11절) | 보호 주기 재생 공유, 확정 종가 보호, 감축·잔량 보호, 돌파 크기 상한 등 30건 (#1436, #1440, #1445, #1446, #1447, #1449, #1450, #1457, #1459, #1467, #1469, #1477, #1490, #1499, #1500, #1503, #1505, #1506, #1508, #1509, #1513, #1514, #1521, #1523, #1524, #1525, #1534, #1535, #1536, #1538) |

## 투자자께: 매수부터 매도·재진입까지 무엇이 달라졌나

"실전"은 실제 계좌 주문에 쓰인다는 뜻이고, "관측"은 주문 없이 기록만 한다는 뜻입니다. 상태는 12/20 운영 서버 설정을 읽어 확인했습니다.

| 단계 | 이전(v2.26.0) | 지금(v2.27.0) | 상태 |
|---|---|---|---|
| 첫 매수 쉼 | 비강세 52주 관문 | + 강세 뒤 횡보(KR·US), 좁은 강세(KR), 늦은 강세·약세장 속 반등·오래 이어지는 약세(US) | 실전 |
| 첫 비중 | 초분할 첫 비중 | 미국 절반, 내려가는 200일선 아래면 다시 절반, 강세장 추격 돌파 절반, 코스피 1~2위 2배 | 실전 |
| 한국 계좌 칸 | 10칸·10종목(강세장 최대 16) | 15칸·종목 기준 20(강세장 최대 32), 업종 한도도 같은 비율 | 실전(한국) |
| 증액 | AI 증액 계획 + 피라미딩 | 미국은 강세장 계단 레일 추가 | 실전(미국) |
| 재진입 | 한국 기준가 복귀형, 미국 20일선 회복 | 한국 52주 신고가 첫날, 미국 20일선 회복 + 신고가, 손절마다 감시 새로 | 실전 |
| 수익 보호선 | 시장 공통 폭 | 한국 장중 고가 기준·강세장 넓게, 미국 비강세 넓게 | 실전 |
| 올린 손절선 | 장중 터치 매도 | 미국은 마감 직전 판단 | 실전(미국) |
| 장기 보유 | 시장당 2종목, 20일·+15% | 한국 승격 안 함·미국 제한 없음, 한국 20일·+10%·미국 30일·+20% | 실전 |
| 스크리닝 | 역발상 가치주 포함 | 역발상 가치주 끔, 자금 유입 트리거는 비율 기준 | 실전 |
| 인버스 ETF | 레인 전용 1칸 | 주식 계좌 칸 공유 | 실전(별도 레인) |

### 첫 매수: 속기 쉬운 장에서는 쉬거나 작게

- 강세로 분류된 날에도 실제로는 힘이 약한 날이 있고, 그런 날의 첫 매수가 손절로 끝나기 쉽습니다. 그래서 강세 라벨을 그대로 믿지 않고,
  강세 직후 횡보(#1453), 한국 좁은 강세(#1473), 미국 늦은 강세(#1473, 기준은 #1501에서 바꿈), 미국 약세장 속 반등(#1479)에서 **정규 첫 매수만** 쉽니다.
- 미국은 내려가는 200일선 아래 40세션 넘게 머물고 1년 신저가가 나온 "오래 이어지는 약세"에서는 첫 매수와 재진입을 모두 쉽니다(#1501).
- 쉬지 않고 크기만 줄이는 경우도 있습니다. 미국 정규 첫 매수는 절반으로 시작하고(#1454), 내려가는 200일선 아래면 거기서 다시 절반입니다(#1475, 겹치면 1/4).
- 판단에 필요한 지수 자료가 모자라면 "모름"으로 기록하고 막지 않습니다. 모든 관문은 스위치 한 줄로 되돌릴 수 있습니다.

### 크게 가는 종목: 더 싣고 다시 타기

- 한국 손절 종목은 **종가로 52주 신고가를 다시 넘는 첫날**에 다시 삽니다. 전 거래일 시장이 강세일 때만 사고, 손절 뒤 120거래일 동안 최대 3번까지 봅니다(#1476).
- 미국은 20일선 회복 신호를 그대로 두고 같은 신고가 신호를 하나 더 붙였습니다(#1483). 같은 종목이 다시 사서 또 손절되면 감시를 새로 엽니다(#1512, #1516).
- 미국 보유 종목은 첫 체결가보다 계단식으로 오르고 전날 강세였으면 다음 날 마감 단계에서 한 계단 더 삽니다(#1452). AI 증액 계획은 그대로 돕니다.
- 강세장에서 52주 고가를 이미 많이 넘은 돌파는 목표로 인정하되 첫 비중을 절반으로 시작합니다(#1451).
- 코스피 시가총액 1~2위 종목은 정규 첫 매수를 2배로 사고, 종목당 상한이 1칸에서 2칸(계좌의 약 20%)이 됩니다(#1474). 한 종목 비중 한도를 올린 위험 한도 변경으로 사용자 승인을 받았습니다.

### 한국 계좌: 15칸

- 한국 계좌 돈을 15칸으로 나눕니다(1칸 = 운용액의 1/15). 종목 수 기준은 20이고, 강세장의 돈 기준 칸 모드에서는 최대 32종목, 업종 한도는 6종목입니다(#1511).
- 설정한 단위 금액의 뜻(운용액의 1/10)은 그대로이고, 1칸 금액만 자동으로 다시 계산합니다. 미국 계좌는 바뀌지 않습니다.
- 포트폴리오 메시지와 대시보드는 돈 칸과 최대 종목 수를 따로 보여 주고(#1515), 누적 수익률은 15칸으로 산 매수를 계좌 비중대로 셉니다(#1517).

### 매도·보유: 시장마다 다르게

- 수익 보호선: 한국은 진입 뒤 고점을 그날 장중 고가로 올리고 강세장 보호 폭을 넓혔습니다. 미국은 강세가 아닌 장의 폭을 넓혔습니다(#1439).
- 장기 보유: 승격 자리를 시장별로 정하고(#1444) 운영 값은 한국 0(승격 안 함, 단계적 신뢰로 계속 보유)·미국 99(사실상 제한 없음)입니다.
  단계적 신뢰 조건도 한국 20거래일·+10%, 미국 30거래일·+20%로 나눴습니다(#1518).
- 미국은 보유 점검이 **올린** 손절선을 장중에 한 번 닿았다고 팔지 않고, 마감 직전 점검에서 그 선의 99.5% 이하일 때 팝니다(#1520). 최초 손절선과 −7% 손절은 장중 그대로입니다.

## 1. 매수 관문·첫 비중·칸 (KR·US)

- **첫 매수 쉼 관문**: 강세 뒤 횡보(KR·US, `BUY_GATE_SIDEWAYS_FROM_BULL_MARKETS`), 좁은 강세(KR)·늦은 강세(US), 약세장 속 반등(US),
  오래 이어지는 약세(US, 재진입도 쉼). 증액·피라미딩·규칙 승인 재진입·보유·매도는 대상이 아닙니다. (#1453, #1473, #1479, #1501)
- **첫 비중**: 미국 정규 첫 매수 절반(`MICRO_SPLIT_FIRST_HALF_MARKETS`), 미국 긴 약세 절반(`LONG_BEAR_FIRST_BUY_HALF_MARKETS`),
  강세장 추격 돌파 절반(`EXTENDED_BREAKOUT_HALF_SIZE`), 코스피 1~2위 2배(`LEADER_FIRST_BUY_MARKETS`). (#1451, #1454, #1474, #1475)
- **한국 계좌 칸**: `KR_ACCOUNT_SLOTS="돈 칸:종목 기준"`. 빈 값이면 지금과 같은 10:10입니다. 피라미딩 예비 칸·업종 한도도 같은 식을 따릅니다. (#1511)
- **매수 지시문**: 늘 "모름"이던 한국 거래대금 순위 줄 삭제, 업종 주도주 문장의 모멘텀 모순 정리, 강세장 돌파 목표의 추격 한도 문장(KR·US × 한/영). (#1451, #1463)
- **판단 모델**: 매수·매도 예비 모델을 gpt-6.1-sol로 맞추고, Codex 판단에 gpt-6.2-sol을 허용했습니다. (#1448, #1455)

## 2. 재진입

- 한국 손절 종목: 52주 신고가 첫날 신호(`REENTRY_V3_NH52_LIVE_MARKETS=KR`), 전날 강세일 때만, 120거래일 감시. (#1476)
- 미국 손절 종목: 20일선 회복 신호 옆에 신고가 신호 감시 추가(`REENTRY_V3_NH52_ADD_MARKETS=US`). 손절·목표·첫 비중은 한국 신고가 신호와 같습니다. (#1483)
- 손절마다 신고가 감시 새로 열기(`REENTRY_V3_REOPEN_ON_STOP_MARKETS`, 운영 KR,US). 미국은 고정된 신고가 감시에도 적용되게 고쳤습니다. (#1512, #1516)

## 3. 매도·보유

- 시장별 수익 보호선 스위치 3개, 운영 값 한국·한국·미국. (#1439)
- 장기 보유 승격 자리 `CORE_HOLD_CAP_BY_MARKET`, 단계적 신뢰 조건 `CORE_HOLD_PROVE_BY_MARKET`. (#1444, #1518)
- 올린 손절선은 마감 직전 판단 `SELL_RAISED_STOP_CLOSE_MARKETS=US`. 이렇게 판 매도도 손절로 기록되어 재진입 감시에 들어갑니다. (#1520)

## 4. 증액

- 미국 강세장 증액 레일(`MICRO_SPLIT_RAIL_ADD_MARKETS`, 기본 US): 정규 첫 매수·재진입 행에만, 피라미딩 행 제외. 국면을 모르면 증액하지 않습니다. (#1452)

## 5. 스크리닝·국면·시장 데이터

- 역발상 가치주 트리거 호출 중지(함수는 남겨 되돌리기 쉬움). (#1465)
- 시총 대비 자금 유입 트리거 점수 변경, 하락한 날 제외(KR·US). (#1480)
- 리포트 분산일을 관문의 Market Pulse 값과 통일, 일봉에 지수 고가·저가. (#1422)
- 한국 장 마감 뒤 작업은 확정 일봉을 기다림, 미국 과거 수급 테스트의 거래일 기준. (#1435, #1437)

## 6. 인버스 ETF 레인

- 한국: 종목당 주식 계좌 칸(`INVERSE_LANE_POOL_KR`). 미국: 업종당 칸, 최대 3업종, −3배 상품은 2/3칸(`INVERSE_LANE_POOL_US`), 지정가 여유 +10%.
  칸 여유가 없거나 잔고가 불확실하면 주문하지 않고 기록만 합니다. 운영에서는 두 스위치 모두 켜져 있습니다. (#1441, #1442)
- 실계좌 동작(주문·체결·거절·청산)을 유지보수 방에 알리고, 알림이 `.env`를 읽게 고쳤습니다. 잔고 대조에서 레인 ETF는 뺍니다. (#1528, #1529)

## 7. ETF 보고서·/etf 질문 응답기

- `/report`·`/us_report`에 ETF·ETN 보고서. 기업 보고서와 같은 작성 단계·양식을 씁니다. (#1481, #1482)
- `/etf`: 한국·미국 ETF 자유 질문 응답. 한국은 KIS 마스터·시세·상위 보유 종목, 미국은 KIS 해외 마스터와 SEC N-PORT 보유 종목. 사실을 먼저 답하고 투자 판단은 하지 않습니다. (#1484, #1487)
- 보유 자료가 없는 한국 ETF 안내, SEC 최신 N-PORT 목록 읽기, 큰 파일 읽기, 테마 펀드 전체 보유, 일시 오류 재시도. (#1485, #1486, #1488, #1489)

## 8. 텔레그램 봇·메시지·대시보드

- `/evaluate`·`/us_evaluate`: 본 매매 로직과 같은 계산값(국면, Market Pulse·분산일, 이평선, 매도 기준, 매수 관문 손익비 하한)으로 판단, 손절가·보호선 안내. (#1434, #1438)
- 매수 보류 알림에 실제 사유, 포트폴리오 메시지·대시보드의 칸 표시, 누적 수익률 계좌 비중. (#1510, #1515, #1517)
- 일본어 번역 PDF가 300초에서 끊기던 문제. (#1530)

## 9. 분석 원장·관측 기록

- 매도 체결 확정 기록(`exit.fill_reconciled`), 원장 조회에 체결 수량·판단가 대비 차이. (#1472)
- 스크리닝 입력 저장과 원장의 같은 실행 번호: 과거 날짜의 스크리닝을 같은 입력으로 재현할 수 있습니다. (#1497, #1502)
- 호가 잔량 기록기(조회·저장만), 한국 스크리닝 대상 종목까지 기록. (#1470, #1532)
- 가상 대형 계좌 장부: 운용액이 훨씬 컸다면 체결이 며칠에 걸쳐 얼마였을지 계산해 쌓습니다. 숫자는 모두 가상이며 실제 체결·수익과 합치지 않습니다. (#1471)

## 10. 운영·백업·알림

- 야간 DB 스냅샷: 2시간 기한, 읽기 스냅샷 고정, 무작위 읽기 검사는 기본 디스크에서, 백업은 db-server 블록 스토리지 한 곳, 예약 스냅샷 경합 감소. (#1494, #1495, #1496, #1498, #1507)
- 한국 전일 시세 조회: 기한 1500초, 장 전 미리 채우기. (#1531, #1533)
- 미국 NYSE 달력(연말·조기 폐장), 미국 예약 주문 거래소 코드 변환, 한국 미체결 추격은 정규장 안에서만, 상태 도구의 옛 cron 이름 인식. (#1456, #1519, #1522, #1527)
- 주간 주도주 리포트 최고가 누락과 문구, 조기 폐장 날 감시 오경보. (#1443)
- 나스닥 200일·1000일선 구간 알림(정보용, 주문 없음). (#1526)

## 11. BTC 데모

- **보호·청산**: 확정 종가 기준 보유 보호와 수수료 증거 보존, 첫 목표 전 유리한 포지션 보호, 반대 방향 확인 움직임에서 진입 방어,
  비상 잔량 청산 대조, 감축 뒤 손절·익절 복원 겹침 정산 복구, 감축 뒤 잔량 보호 창(선택). (#1457, #1459, #1467, #1505, #1506, #1525, #1536)
- **판단·초안**: 진입 초안에 확인된 반응 여유, 감축 크기 검토 분리, 보유 경로 비교, 보유 지침·배치 선택 대칭, 검토 지침의 비용 계산, 돌파 진입 크기 상한,
  조건부 진입 만료 지침. (#1469, #1490, #1500, #1509, #1513, #1524, #1538)
- **주문 상태**: 주문 갱신 거절 단계 보존, 대기 계획 교체 인계, 조건부 진입 사전 기록 거절 구분, 가격 리셋 뒤 승인 진입 재개, 정상 데모 위험 복원과 사고 기록. (#1440, #1445, #1446, #1447, #1450)
- **재생·백테스트**: 보호 주기를 재생과 공유, 데모 정책으로 재생, 검토 증거 일관, 돌파 보호 재생, 잔량 경로 오프라인 비교, 잔량 보호 검토,
  시세·펀딩 시각 경계와 성과 검증 보강. (#1436, #1477, #1499, #1514, #1521, #1523, #1534)
- **기록 읽기**: 금융 기록 커서 검증·정렬 없는 읽기·병행 읽기, 변화 없는 보유의 중복 읽기 감소. (#1449, #1503, #1508, #1535)
- 24시간 무경보와 비용 차감 뒤 개선(M5)은 이번 범위에서도 입증되지 않았습니다.

## 12. 하네스·연구 기록

- 하네스: 스크리닝과 매수는 한 쌍·연구 엔진은 운영의 쌍둥이, 판정은 본 연구 엔진으로만, 백테스트 신뢰도 보고, 매매 규칙은 시장별로 설계·판정. (#1462, #1491, #1492, #1504)
- 연구 엔진이 옮겨 쓰는 업종 한도를 테스트로 고정. (#1460)
- 책의 시장 방향 모델을 오프라인 비교 기준선으로 추가(운영 경로에서 쓰지 않음). (#1423)
- 연구 기록 92~109차(직접 커밋 21개): 보유 교체·칸 부족 대안, 실제 후보 엔진의 칸 점유, 매도 규칙 재판정, 장기 보유 상한, 매수 지침 AI 재생,
  미국 지수 초과 방안, 하향식 스크리닝 이식 가능성 등. 운영에 올린 것은 위 매도·보유·관문 변경이고, 나머지는 기각 또는 모름으로 `docs/RESEARCH_LESSONS_ko.md`·`docs/HYPOTHESIS_REGISTRY_ko.md`에 남았습니다.

## 개발자용 상세 — 동일 가중치 커밋 집계

`v2.26.0..1c60708c`의 **274개 커밋을 모두 오래된 순서부터 확인**했습니다. 각 커밋은 1표이며 날짜·최근성·변경 줄 수·작성자·PR 크기에 가중치를 더 주지 않았습니다.
비병합 커밋(150개)은 소속 PR의 주된 목적 하나에만 배정하고, 병합 커밋(124개, PR 병합 99개)은 따로 셌습니다. PR이 없는 직접 커밋 **21개**도 포함했습니다(모두 연구 기록 문서).
BTC 비병합 커밋이 많은 것은 BTC 작업이 작은 커밋을 많이 남기기 때문이며, 커밋 수가 중요도·완성도·수익성 점수라는 뜻은 아닙니다.

<details>
<summary>274개 커밋의 주제별 집계 펼치기</summary>

| 작업 묶음 | 커밋 | 비율 | PR |
|---|---:|---:|---:|
| 매수 관문·첫 비중·칸 (`buy_rules`) | 14 | 5.1% | 12 |
| 재진입 (`reentry`) | 5 | 1.8% | 4 |
| 매도·보유 (`sell_hold`) | 6 | 2.2% | 4 |
| 증액 (`micro_split`) | 1 | 0.4% | 1 |
| 스크리닝·국면·시장 데이터 (`screening_regime_data`) | 5 | 1.8% | 5 |
| 인버스 ETF 레인 (`inverse`) | 4 | 1.5% | 4 |
| ETF 보고서·/etf (`etf_bot`) | 13 | 4.7% | 8 |
| 봇·메시지·대시보드 (`messages_dashboard`) | 6 | 2.2% | 6 |
| 분석 원장·관측 기록 (`observability`) | 10 | 3.6% | 6 |
| 운영·백업·알림 (`ops_security`) | 13 | 4.7% | 13 |
| 하네스·연구 기록 (`harness_research`) | 30 | 10.9% | 6 |
| BTC 데모 (`btc`) | 43 | 15.7% | 30 |
| 병합 커밋 (`merge`) | 124 | 45.3% | - |
| **합계** | **274** | 100% | 99 |

| 기간(KST 커밋일) | 전체 | 비병합 | 병합 |
|---|---:|---:|---:|
| 2026-11-27–2026-11-30 | 58 | 38 | 20 |
| 2026-12-01–2026-12-06 | 68 | 38 | 30 |
| 2026-12-07–2026-12-13 | 84 | 42 | 42 |
| 2026-12-14–2026-12-19 | 64 | 32 | 32 |

PR 없는 직접 커밋 21개:

| 커밋 | 날짜 | 제목 |
|---|---|---|
| `491dac5b` | 2026-11-27 | docs: research lessons — holding swap and slot-shortage alternatives, real account rarely full (round 92) |
| `065c9897` | 2026-11-27 | docs: 92차 정정 — 실제 보유 수는 당시 기능 기준으로 읽는다 |
| `36bd72e7` | 2026-11-28 | docs: 93차 — 실제 후보 엔진의 칸 점유와 한국 재진입 실제 가격대 재생 |
| `e9587b0a` | 2026-11-28 | docs: 95차 — 매도 규칙 재판정, 엔진의 장기 보유 상한 누락 |
| `f347ecfa` | 2026-11-28 | docs: 96차 — 장기 보유 상한·#1439 반영 엔진 재측정 |
| `ab4a0251` | 2026-11-28 | docs: H-1128-market-trail 96차 상한 엔진 재측정·US 반증 관찰 포인트 |
| `fcc56942` | 2026-11-28 | docs: 94차 매수 지침 AI 재생 선별력 결과 기록 |
| `7b3cc1d6` | 2026-11-29 | docs: 98차 장기 보유 두 후보 반영 전 검증 기록 |
| `91d9a1d6` | 2026-11-29 | docs: 99차 엔진 6건 수리 재측정 기록 (#1439 미국 부호 뒤집힘, 조정장 오전 휴식 손해) |
| `aa191b1f` | 2026-11-29 | docs: H-1128-market-trail 99차 수리 엔진 재측정 — US 효과 소멸 |
| `20fcec56` | 2026-11-29 | docs: 97차 매수 지침 변형 AI 재생 짝 비교 기록 |
| `46e94601` | 2026-11-29 | docs: 100차 기록 — #1439 미국·오전 휴식 값은 한 건(MSTR) 의존으로 정정 |
| `2a9ea026` | 2026-11-29 | docs: H-1128-market-trail 100차 정정 — US 차이는 MSTR 한 건 의존, 효과 0 근처 |
| `b383f739` | 2026-11-29 | docs: 101차 미국 지수 초과 다섯 방안 측정 기록 |
| `f956a128` | 2026-11-30 | docs: H-1130-core-cap-by-market LIVE 반영 기록 (db-server 11/30) |
| `0c9aadc3` | 2026-11-30 | docs: 102차 기록 — 101차 남은 측정, 상한 풀기 이득은 NVDA와 무관·수준은 의존 |
| `f2de1708` | 2026-11-30 | docs: 103차 기록 — 미국 구조 진단, 지수 잣대 정정(+70.9), 쉬는 돈 레인 약한 후보 |
| `ebead4ab` | 2026-11-30 | docs: 104차 기록 — 쉬는 돈 레인 기각 |
| `21a94d8c` | 2026-11-30 | docs: 105차 기록 — 2026 미국 진단, 실제 후보의 초대형주 쏠림 발견 |
| `e3feabaf` | 2026-11-30 | docs: 106차 기록 — 크기 쏠림 원인은 유니버스, 순위 변형 기각 |
| `f1829550` | 2026-11-30 | docs: 109차 기록 — 하향식 스크리닝 5년 엔진 이식 불가(MISSING), 11개월 영향 작음 |

</details>

## 개발자용 상세 — PR별 변경 규모

<details>
<summary>병합 PR 99개 펼치기</summary>

| PR | 제목 | 분류 | 규모 |
|---|---|---|---|
| [#1435](https://github.com/dragon1086/prism-insight/pull/1435) | test: US 과거 수급 대체 테스트를 NYSE 거래일로 생성 | 스크리닝·국면·시장 데이터 | 1 files, +6/−2 |
| [#1434](https://github.com/dragon1086/prism-insight/pull/1434) | feat(bot): /evaluate가 본 매매 로직의 국면·추세·기준으로 판단 | 봇·메시지·대시보드 | 4 files, +340/−49 |
| [#1436](https://github.com/dragon1086/prism-insight/pull/1436) | refactor: share BTC protection cycle with replay | BTC 데모 | 5 files, +100/−33 |
| [#1437](https://github.com/dragon1086/prism-insight/pull/1437) | fix: KR after-close jobs wait for KIS settled daily bars | 스크리닝·국면·시장 데이터 | 3 files, +5/−4 |
| [#1438](https://github.com/dragon1086/prism-insight/pull/1438) | fix(bot): give /evaluate holders a stop price and a protection line in plain terms | 봇·메시지·대시보드 | 3 files, +32/−5 |
| [#1439](https://github.com/dragon1086/prism-insight/pull/1439) | feat(sell): market-specific trail widths and KR intraday-high peak (switches) | 매도·보유 | 15 files, +150/−27 |
| [#1440](https://github.com/dragon1086/prism-insight/pull/1440) | fix: retain BTC order renewal rejection stage | BTC 데모 | 3 files, +51/−4 |
| [#1422](https://github.com/dragon1086/prism-insight/pull/1422) | fix: unify report distribution days with the Market Pulse gate value; add index high/low to DailyBar | 스크리닝·국면·시장 데이터 | 7 files, +219/−276 |
| [#1423](https://github.com/dragon1086/prism-insight/pull/1423) | feat: Dr. K market-direction model as an offline shadow baseline (no production reach) | 하네스·연구 기록 | 4 files, +1522/−0 |
| [#1441](https://github.com/dragon1086/prism-insight/pull/1441) | feat: 인버스 레인 한국 칸 통합 (INVERSE_LANE_POOL_KR, 기본 꺼짐) | 인버스 ETF 레인 | 11 files, +107/−6 |
| [#1442](https://github.com/dragon1086/prism-insight/pull/1442) | feat: 미국 인버스 지정가 여유 +10% · 칸 통합 옵션 (INVERSE_LANE_POOL_US, 기본 꺼짐) | 인버스 ETF 레인 | 8 files, +63/−7 |
| [#1443](https://github.com/dragon1086/prism-insight/pull/1443) | fix: weekly runner report prices all candidates; no watchdog alert on US early close | 운영·백업·알림 | 3 files, +24/−2 |
| [#1444](https://github.com/dragon1086/prism-insight/pull/1444) | feat: 시장별 장기 보유 상한 스위치 (CORE_HOLD_CAP_BY_MARKET, 기본 변화 없음) | 매도·보유 | 5 files, +66/−5 |
| [#1445](https://github.com/dragon1086/prism-insight/pull/1445) | Hand off verified BTC pending plan replacements | BTC 데모 | 4 files, +303/−8 |
| [#1446](https://github.com/dragon1086/prism-insight/pull/1446) | fix(btc): distinguish conditional entry prewrite rejection | BTC 데모 | 6 files, +63/−1 |
| [#1447](https://github.com/dragon1086/prism-insight/pull/1447) | feat(btc): resume approved conditional entries after price reset | BTC 데모 | 10 files, +470/−6 |
| [#1448](https://github.com/dragon1086/prism-insight/pull/1448) | fix: BUY/SELL 예비 모델을 gpt-6.1-sol로 | 매수 관문·첫 비중·칸 | 5 files, +7/−7 |
| [#1449](https://github.com/dragon1086/prism-insight/pull/1449) | fix(btc): validate canonical finance cursors directly | BTC 데모 | 4 files, +70/−12 |
| [#1450](https://github.com/dragon1086/prism-insight/pull/1450) | fix(btc): restore normal demo risk with a bound incident receipt | BTC 데모 | 3 files, +213/−31 |
| [#1451](https://github.com/dragon1086/prism-insight/pull/1451) | feat: bull-regime 2a target without the chase limit, half first size on that path | 매수 관문·첫 비중·칸 | 8 files, +153/−23 |
| [#1452](https://github.com/dragon1086/prism-insight/pull/1452) | feat: US bull add rail next to the AI add plans | 증액 | 7 files, +450/−11 |
| [#1453](https://github.com/dragon1086/prism-insight/pull/1453) | feat: pause regular first buys while sideways follows a bull run (KR/US) | 매수 관문·첫 비중·칸 | 11 files, +404/−1 |
| [#1454](https://github.com/dragon1086/prism-insight/pull/1454) | feat: US regular first buy starts at half size | 매수 관문·첫 비중·칸 | 3 files, +93/−4 |
| [#1455](https://github.com/dragon1086/prism-insight/pull/1455) | feat: allow gpt-6.2-sol for BUY/SELL Codex decisions | 매수 관문·첫 비중·칸 | 3 files, +9/−2 |
| [#1456](https://github.com/dragon1086/prism-insight/pull/1456) | fix: KR fill chaser skips outside the regular session | 운영·백업·알림 | 2 files, +25/−0 |
| [#1457](https://github.com/dragon1086/prism-insight/pull/1457) | Guard BTC demo entries against confirmed opposing moves | BTC 데모 | 5 files, +143/−5 |
| [#1459](https://github.com/dragon1086/prism-insight/pull/1459) | Protect favorable BTC demo positions before the first target | BTC 데모 | 5 files, +284/−8 |
| [#1460](https://github.com/dragon1086/prism-insight/pull/1460) | test: pin the sector cap mirrored by the research engine | 하네스·연구 기록 | 1 files, +13/−2 |
| [#1462](https://github.com/dragon1086/prism-insight/pull/1462) | docs: pair screening with BUY and keep the research engine a twin | 하네스·연구 기록 | 6 files, +26/−1 |
| [#1463](https://github.com/dragon1086/prism-insight/pull/1463) | fix: remove the always-unknown rank line and the sector-leader momentum contradiction from the BUY prompt | 매수 관문·첫 비중·칸 | 8 files, +27/−18 |
| [#1465](https://github.com/dragon1086/prism-insight/pull/1465) | feat: stop calling the Contrarian Value trigger (KR/US screening + BUY prompt) | 스크리닝·국면·시장 데이터 | 12 files, +39/−60 |
| [#1467](https://github.com/dragon1086/prism-insight/pull/1467) | Reconcile BTC emergency residual exits | BTC 데모 | 2 files, +161/−3 |
| [#1469](https://github.com/dragon1086/prism-insight/pull/1469) | Show confirmed reaction room in BTC demo entry drafts | BTC 데모 | 9 files, +196/−10 |
| [#1470](https://github.com/dragon1086/prism-insight/pull/1470) | feat: 호가 스냅샷 기록기 (조회·저장 전용) | 분석 원장·관측 기록 | 4 files, +453/−0 |
| [#1471](https://github.com/dragon1086/prism-insight/pull/1471) | feat: 가상 대형 계좌 장부 도구 (가상 체결 기록, 매매 경로 변경 없음) | 분석 원장·관측 기록 | 4 files, +833/−0 |
| [#1472](https://github.com/dragon1086/prism-insight/pull/1472) | feat: 매도 체결 확정 기록 (exit.fill_reconciled) | 분석 원장·관측 기록 | 7 files, +574/−40 |
| [#1473](https://github.com/dragon1086/prism-insight/pull/1473) | feat: 속기 쉬운 강세에서 정규 첫 매수 쉼 (한국 좁은 강세·미국 늦은 강세) | 매수 관문·첫 비중·칸 | 19 files, +970/−14 |
| [#1474](https://github.com/dragon1086/prism-insight/pull/1474) | feat: 코스피 시가총액 1~2위 종목의 정규 첫 매수 2배 (KR, 종목 상한 2칸) | 매수 관문·첫 비중·칸 | 14 files, +558/−31 |
| [#1475](https://github.com/dragon1086/prism-insight/pull/1475) | feat: 미국 긴 약세장 보험 — 내려가는 200일선 아래에서는 정규 첫 매수 절반 | 매수 관문·첫 비중·칸 | 10 files, +409/−9 |
| [#1476](https://github.com/dragon1086/prism-insight/pull/1476) | feat(reentry): 한국 손절 종목 재진입 신호를 52주 신고가 첫날로 교체 (NH52, 사용자 승인 LIVE) | 재진입 | 16 files, +520/−43 |
| [#1480](https://github.com/dragon1086/prism-insight/pull/1480) | fix: rank the value-to-cap trigger by ratio and drop down days | 스크리닝·국면·시장 데이터 | 4 files, +77/−14 |
| [#1479](https://github.com/dragon1086/prism-insight/pull/1479) | feat: rest US regular first buys in a bull-labelled session while the S&P 500 200-session average falls | 매수 관문·첫 비중·칸 | 9 files, +192/−6 |
| [#1481](https://github.com/dragon1086/prism-insight/pull/1481) | feat: ETF/ETN reports for /report and /us_report | ETF 보고서·/etf | 13 files, +691/−12 |
| [#1482](https://github.com/dragon1086/prism-insight/pull/1482) | feat: build ETF reports with the company report's writers and layout | ETF 보고서·/etf | 5 files, +453/−147 |
| [#1483](https://github.com/dragon1086/prism-insight/pull/1483) | feat(reentry): US stop exits add a 52-week new-high re-entry next to MA20R | 재진입 | 14 files, +328/−49 |
| [#1484](https://github.com/dragon1086/prism-insight/pull/1484) | feat: /etf Telegram assistant for Korean and US ETFs | ETF 보고서·/etf | 10 files, +1058/−10 |
| [#1485](https://github.com/dragon1086/prism-insight/pull/1485) | fix: state which Korean ETFs have no holdings data in /etf | ETF 보고서·/etf | 1 files, +6/−5 |
| [#1486](https://github.com/dragon1086/prism-insight/pull/1486) | fix: read the latest N-PORT from the SEC HTML filing list | ETF 보고서·/etf | 3 files, +32/−6 |
| [#1487](https://github.com/dragon1086/prism-insight/pull/1487) | feat: /etf answers lead with facts; same-index US holdings as reference | ETF 보고서·/etf | 3 files, +79/−7 |
| [#1488](https://github.com/dragon1086/prism-insight/pull/1488) | fix: read large N-PORT filings; stop the SEC roll only on a refusal | ETF 보고서·/etf | 4 files, +56/−12 |
| [#1489](https://github.com/dragon1086/prism-insight/pull/1489) | fix: keep full holdings of US theme funds; retry transient SEC errors | ETF 보고서·/etf | 3 files, +28/−2 |
| [#1491](https://github.com/dragon1086/prism-insight/pull/1491) | docs: research tool boundary — main-engine verdicts, simplified engines in sync | 하네스·연구 기록 | 7 files, +98/−5 |
| [#1490](https://github.com/dragon1086/prism-insight/pull/1490) | Align BTC conditional entry expiry guidance | BTC 데모 | 2 files, +36/−0 |
| [#1492](https://github.com/dragon1086/prism-insight/pull/1492) | docs: add the backtest trust report to the harness | 하네스·연구 기록 | 7 files, +89/−1 |
| [#1477](https://github.com/dragon1086/prism-insight/pull/1477) | Use the BTC demo policy in native replay | BTC 데모 | 14 files, +275/−41 |
| [#1494](https://github.com/dragon1086/prism-insight/pull/1494) | fix: give the nightly DB snapshot two hours on slower backup storage | 운영·백업·알림 | 1 files, +1/−1 |
| [#1495](https://github.com/dragon1086/prism-insight/pull/1495) | fix: pin one read snapshot so live writes cannot restart the nightly DB copy | 운영·백업·알림 | 2 files, +32/−0 |
| [#1496](https://github.com/dragon1086/prism-insight/pull/1496) | fix: run the nightly snapshot's random-read checks on the local disk | 운영·백업·알림 | 3 files, +112/−8 |
| [#1498](https://github.com/dragon1086/prism-insight/pull/1498) | fix: keep nightly DB backups on db-server block storage only | 운영·백업·알림 | 4 files, +26/−126 |
| [#1499](https://github.com/dragon1086/prism-insight/pull/1499) | Keep BTC review evidence consistent across live and replay checks | BTC 데모 | 12 files, +107/−15 |
| [#1500](https://github.com/dragon1086/prism-insight/pull/1500) | Make BTC holding guidance and optional layout selection symmetric | BTC 데모 | 5 files, +92/−13 |
| [#1497](https://github.com/dragon1086/prism-insight/pull/1497) | feat: keep each trigger batch's market frames for screening replay | 분석 원장·관측 기록 | 5 files, +56/−0 |
| [#1501](https://github.com/dragon1086/prism-insight/pull/1501) | feat: US sustained-bear pause and late-bull pause on the 200-session average | 매수 관문·첫 비중·칸 | 9 files, +230/−18 |
| [#1503](https://github.com/dragon1086/prism-insight/pull/1503) | Stream verified BTC finance cursors without a temporary sort | BTC 데모 | 3 files, +46/−15 |
| [#1502](https://github.com/dragon1086/prism-insight/pull/1502) | fix: stamp one run id on a batch's screening inputs and its ledger rows | 분석 원장·관측 기록 | 6 files, +44/−11 |
| [#1504](https://github.com/dragon1086/prism-insight/pull/1504) | docs: trading rules are designed and judged per market | 하네스·연구 기록 | 3 files, +9/−5 |
| [#1505](https://github.com/dragon1086/prism-insight/pull/1505) | feat: protect qualifying BTC demo holdings on a confirmed close | BTC 데모 | 7 files, +195/−12 |
| [#1506](https://github.com/dragon1086/prism-insight/pull/1506) | feat: preserve verified demo fee evidence for first-close protection | BTC 데모 | 3 files, +147/−6 |
| [#1507](https://github.com/dragon1086/prism-insight/pull/1507) | fix: reduce scheduled SQLite snapshot contention | 운영·백업·알림 | 3 files, +124/−10 |
| [#1508](https://github.com/dragon1086/prism-insight/pull/1508) | fix: reduce redundant reads on unchanged BTC demo holds | BTC 데모 | 3 files, +161/−6 |
| [#1509](https://github.com/dragon1086/prism-insight/pull/1509) | feat: separate BTC reduction size review from action selection | BTC 데모 | 2 files, +311/−0 |
| [#1510](https://github.com/dragon1086/prism-insight/pull/1510) | fix(kr): 매수 보류 알림에 실제 차단 사유 표시 | 봇·메시지·대시보드 | 2 files, +39/−2 |
| [#1511](https://github.com/dragon1086/prism-insight/pull/1511) | feat: KR account slot switch KR_ACCOUNT_SLOTS (default off) | 매수 관문·첫 비중·칸 | 15 files, +465/−51 |
| [#1512](https://github.com/dragon1086/prism-insight/pull/1512) | feat: optional per-stop NH52 re-entry watch (REENTRY_V3_REOPEN_ON_STOP_MARKETS, default off) | 재진입 | 7 files, +145/−3 |
| [#1513](https://github.com/dragon1086/prism-insight/pull/1513) | feat: compare BTC holding paths before drafting | BTC 데모 | 10 files, +386/−8 |
| [#1514](https://github.com/dragon1086/prism-insight/pull/1514) | feat: replay BTC breakout protection after a confirmed holding review | BTC 데모 | 3 files, +473/−0 |
| [#1515](https://github.com/dragon1086/prism-insight/pull/1515) | fix: separate money slots from the holding-count limit in portfolio message and dashboard | 봇·메시지·대시보드 | 13 files, +280/−36 |
| [#1516](https://github.com/dragon1086/prism-insight/pull/1516) | feat: let the per-stop re-entry switch reach the US pinned new-high watch | 재진입 | 5 files, +29/−7 |
| [#1517](https://github.com/dragon1086/prism-insight/pull/1517) | fix: count 15-slot trades at their account share in cumulative returns | 봇·메시지·대시보드 | 4 files, +24/−7 |
| [#1518](https://github.com/dragon1086/prism-insight/pull/1518) | feat: per-market proof point for staged trust (CORE_HOLD_PROVE_BY_MARKET, default unchanged) | 매도·보유 | 6 files, +128/−12 |
| [#1519](https://github.com/dragon1086/prism-insight/pull/1519) | fix: use the NYSE calendar for US year-end next-day and early-close checks | 운영·백업·알림 | 3 files, +48/−30 |
| [#1520](https://github.com/dragon1086/prism-insight/pull/1520) | feat: judge a raised stop at the close behind SELL_RAISED_STOP_CLOSE_MARKETS (default off) | 매도·보유 | 19 files, +366/−34 |
| [#1521](https://github.com/dragon1086/prism-insight/pull/1521) | fix: BTC 백테스트의 시세·펀딩 시각 경계와 성과 검증 보강 | BTC 데모 | 13 files, +215/−58 |
| [#1522](https://github.com/dragon1086/prism-insight/pull/1522) | fix: feature_status accepts the legacy close-window cron name | 운영·백업·알림 | 2 files, +7/−1 |
| [#1523](https://github.com/dragon1086/prism-insight/pull/1523) | feat: BTC 보유 초안의 잔량 경로를 오프라인에서 비교 | BTC 데모 | 4 files, +323/−10 |
| [#1524](https://github.com/dragon1086/prism-insight/pull/1524) | fix: BTC 검토 지침을 선택 가능 동작과 비용 계산에 맞춤 | BTC 데모 | 2 files, +44/−4 |
| [#1525](https://github.com/dragon1086/prism-insight/pull/1525) | fix: BTC 감축 후 손절과 익절 주문 복원이 겹칠 때 최종 정산 복구 | BTC 데모 | 3 files, +141/−19 |
| [#1526](https://github.com/dragon1086/prism-insight/pull/1526) | feat: Nasdaq 200/1000-day band alert to the maintenance chat | 운영·백업·알림 | 4 files, +147/−2 |
| [#1527](https://github.com/dragon1086/prism-insight/pull/1527) | fix: map US quote exchange codes to order codes for reserved orders | 운영·백업·알림 | 2 files, +13/−0 |
| [#1528](https://github.com/dragon1086/prism-insight/pull/1528) | feat: inverse lane live actions to the maintenance chat; reconcile skips lane ETFs | 인버스 ETF 레인 | 5 files, +75/−4 |
| [#1529](https://github.com/dragon1086/prism-insight/pull/1529) | fix: inverse lane alert loads .env before sending | 인버스 ETF 레인 | 2 files, +16/−0 |
| [#1530](https://github.com/dragon1086/prism-insight/pull/1530) | fix(proxy): 일본어 번역 PDF가 300초에서 잘리던 문제 | 봇·메시지·대시보드 | 2 files, +43/−1 |
| [#1531](https://github.com/dragon1086/prism-insight/pull/1531) | fix(kr-snapshot): 1500s deadline for the cold previous-day KIS history fetch | 운영·백업·알림 | 2 files, +25/−2 |
| [#1532](https://github.com/dragon1086/prism-insight/pull/1532) | feat(orderbook): record the KR screening universe in the quote snapshots | 분석 원장·관측 기록 | 3 files, +134/−14 |
| [#1533](https://github.com/dragon1086/prism-insight/pull/1533) | feat(kr-snapshot): warm the previous-session price cache before the open | 운영·백업·알림 | 4 files, +82/−0 |
| [#1534](https://github.com/dragon1086/prism-insight/pull/1534) | Review BTC residual protection using recorded decisions and fills | BTC 데모 | 3 files, +506/−0 |
| [#1535](https://github.com/dragon1086/prism-insight/pull/1535) | Overlap BTC cursor index reads with flat account capture | BTC 데모 | 2 files, +219/−8 |
| [#1536](https://github.com/dragon1086/prism-insight/pull/1536) | Add an opt-in demo residual protection window after confirmed reductions | BTC 데모 | 10 files, +674/−202 |
| [#1538](https://github.com/dragon1086/prism-insight/pull/1538) | feat: bound demo breakout sizing before calculated selection | BTC 데모 | 10 files, +231/−10 |

</details>

## 검증

- 커밋 집합을 `git rev-list v2.26.0..1c60708c`과 대조해 274개 전부가 한 번씩, 하나의 분류로만 들어갔는지 스크립트로 확인했습니다.
  병합 PR 99개의 병합 커밋 SHA를 GitHub 기록과 대조했고, 이 문서 본문이 99개 PR을, 부록이 직접 커밋 21개를 모두 언급하는지 스크립트로 확인했습니다.
- `v2.26.0` 태그는 `88111caf`(PR #1433, v2.26.0 노트 병합)를 가리킵니다. 이번 범위는 그 다음부터입니다.
- 운영 서버(db-server)는 `1c60708c`(#1538)에 있음을 읽기 전용으로 확인했습니다. 앱 서버(봇)는 `563e1026`(#1517, 12/15)에 있어 ETF 보고서·`/etf`·`/evaluate` 변경은 들어가 있습니다.
- 같은 확인에서 켜져 있던 값: `BUY_GATE_NARROW_BULL_MARKETS=KR`, `BUY_GATE_EXTENDED_BULL_MARKETS=US`, `BUY_GATE_BEAR_RALLY_MARKETS=US`, `BUY_GATE_SUSTAINED_BEAR_MARKETS=US`,
  `BUY_GATE_SIDEWAYS_FROM_BULL_MARKETS=KR,US`, `LEADER_FIRST_BUY_MARKETS=KR`, `LONG_BEAR_FIRST_BUY_HALF_MARKETS=US`, `MICRO_SPLIT_FIRST_HALF_MARKETS=US`, `MICRO_SPLIT_RAIL_ADD_MARKETS=US`
  (여기까지 코드 기본값), `REENTRY_V3_NH52_LIVE_MARKETS=KR`, `REENTRY_V3_NH52_ADD_MARKETS=US`, `REENTRY_V3_REOPEN_ON_STOP_MARKETS=KR,US`, `SELL_RAISED_STOP_CLOSE_MARKETS=US`,
  `SELL_PEAK_DAY_HIGH_MARKETS=KR`, `SELL_WIDE_BULL_BAND_MARKETS=KR`, `SELL_WIDE_WEAK_BAND_MARKETS=US`, `CORE_HOLD_CAP_BY_MARKET=KR=0,US=99`, `CORE_HOLD_PROVE_BY_MARKET=KR=20:0.10,US=30:0.20`,
  `KR_ACCOUNT_SLOTS=15:20`, `BULL_MONEY_SLOT_MARKETS=KR,US`, `PYRAMID_RESERVE_SLOTS=2`, crontab의 `INVERSE_LANE_POOL_KR=1`·`INVERSE_LANE_POOL_US=1`.
- **아직 관측하지 않은 것(이 문서에서 확인 안 함)**: 12/12 이후 미국 오래 이어지는 약세·늦은 강세 새 기준의 첫 적용, 미국 올린 손절선 마감 판단(#1520)의 첫 매도 사례,
  손절마다 감시 새로 열기의 첫 재진입, 한국 15칸 계좌로 산 첫 매도 기록, 미국 신고가 다시 타기의 첫 매수, BTC 감축 뒤 잔량 보호 창의 첫 적용.
- 테스트·스모크는 실제 주문이나 정기 배치의 성공을 뜻하지 않으며, 관측·재생 결과는 수익성의 증명이 아닙니다.

## 업데이트 방법

```bash
git status --short --branch
git fetch origin --tags
git show --no-patch --oneline v2.27.0
```

- 실제 배포는 `docs/SERVER_GIT_OPERATIONS_ko.md`에 따라 clean 대상에 확인한 commit을 fast-forward하고 변경 범위별 검증을 합니다. 위 명령은 자동 업그레이드가 아닙니다.
- **기본 켜짐 주의**: 첫 매수 관문·첫 비중 변경과 신고가 다시 타기(한국 교체·미국 추가)는 코드 기본값이 켜짐입니다(위 "검증"의 앞부분). 끄려면 해당 스위치를 빈 값으로 둡니다.
- **기본 꺼짐**: 손절마다 감시 새로 열기, 올린 손절선 마감 판단, 시장별 수익 보호선, 장기 보유 자리·조건, 한국 칸, 인버스 칸 통합은 운영과 같게 쓰려면 위 값을 `.env`나 cron 줄에 넣습니다.
- **예약 작업**: 한국 전일 시세 미리 채우기(`tools/warm_kr_history.py`), 나스닥 구간 알림(`tools/watch_nasdaq_ma_band.py`), 호가 기록기·가상 대형 계좌 장부는 cron에 직접 등록합니다.
- **봇**: ETF 기능은 앱 서버의 ETF 자료 DB(`runtime/etf_universe.sqlite`)와 갱신 cron이 필요합니다.

## 참고 사항과 알려진 한계

- **태그에 코드가 포함됨, 기능이 켜져 있음, 운영 검증 완료, 수익성 입증은 서로 다릅니다.**
- 첫 매수 관문과 첫 비중 변경이 3주 안에 여럿 겹쳤습니다. 각 변경의 효과를 따로 떼어 보기 어려우니 2주 점검에서 막힌 후보의 이후 최고·최저 수익률로 다시 봅니다.
- 코스피 1~2위 2배는 한 종목 비중 상한을 10%에서 20%로 올린 위험 한도 변경입니다.
- 한국 15칸 계좌는 1칸 금액이 작아지고 보유 종목 수가 늘어나는 방향입니다. 아직 15칸으로 산 종목의 매도 기록이 없어 누적 수익률 표시는 바뀌지 않았습니다.
- 미국 신고가 다시 타기는 20일선 회복 신호와 함께 돌아 칸을 더 쓸 수 있습니다.
- 장기 보유 승격을 한국에서 끈 것(자리 0)은 되돌릴 수 있게 만들었습니다. 이미 승격된 보유분은 그대로 관리합니다.
- BTC 변경은 데모 범위이고, 어떤 변경도 수익성을 입증하지 않았습니다.

## 텔레그램 공지

### 한국어

```text
🚀 PRISM-INSIGHT v2.27.0 업데이트

11월 27일부터 12월 19일까지 커밋 274개, PR 99개입니다. 이번 버전은 속기 쉬운 장에서 덜 사고, 크게 가는 종목은 신고가에서 다시 타는 쪽으로 움직였습니다.

🛡 속기 쉬운 장에서 첫 매수 쉬기
· 강세장 직후 횡보로 바뀐 날은 새로 사지 않습니다(한국·미국)
· 한국은 오르는 종목이 적은 '좁은 강세', 미국은 지수가 200일선보다 8.8% 넘게 위인 '늦은 강세'에서 쉽니다
· 미국은 200일선이 아직 내려가는 중의 반등, 1년 신저가가 나온 긴 약세에서도 쉽니다
· 미국 첫 매수는 절반으로 시작하고, 내려가는 200일선 아래면 다시 절반으로 줄입니다

🔁 52주 신고가에서 다시 타기
· 한국 손절 종목은 종가로 52주 신고가를 다시 넘는 첫날 다시 삽니다(전날 강세일 때만)
· 미국은 20일선 회복 신호에 신고가 신호를 더했습니다
· 같은 종목이 또 손절되면 감시를 새로 엽니다

📈 크게 가는 종목에 더 싣기
· 미국 보유 종목은 강세장에서 계단식으로 오르면 한 계단씩 더 삽니다
· 코스피 시가총액 1~2위 종목은 첫 매수를 2배로 삽니다(종목당 최대 약 20%)
· 한국 계좌는 15칸으로 나눠 더 많은 종목을 담을 수 있습니다

🏃 매도·보유
· 수익 보호선을 시장별로 다르게 잡습니다(한국은 장중 고가 기준)
· 미국은 보유 점검이 올린 손절선을 장 마감 직전에만 판단합니다
· 장기 보유 조건을 한국 20일·+10%, 미국 30일·+20%로 나눴습니다

🎯 스크리닝
· 역발상 가치주 트리거를 껐습니다
· '시총 대비 자금 유입' 트리거는 금액이 아니라 비율로 고릅니다

📊 ETF
· /report, /us_report로 ETF·ETN 보고서를 받을 수 있습니다
· /etf로 한국·미국 ETF를 자유롭게 물어볼 수 있습니다(투자 판단은 하지 않습니다)

⚙️ 기록·운영
· 매도 체결가 확정 기록, 스크리닝 재현용 입력 저장, 호가 잔량 기록을 넣었습니다
· 매수 보류 알림에 실제 막힌 이유를 보여 줍니다
· 나스닥 200일·1000일선 구간 알림을 추가했습니다(정보용)

₿ BTC 데모
· 확정 종가 기준 보유 보호, 감축 뒤 남은 물량 보호, 돌파 진입 크기 상한을 넣었습니다(데모 계좌, 수익성 미입증)

릴리즈노트:
https://github.com/dragon1086/prism-insight/releases/tag/v2.27.0

가상 운용·연구 및 소프트웨어 변경 안내이며 투자 권유가 아닙니다.
```

### English

```text
🚀 PRISM-INSIGHT v2.27.0 update

November 27 to December 19: 274 commits and 99 PRs. This release buys less on days that only look strong, and gets back on big winners at new highs.

🛡 Skipping first buys on deceptive days
· No new buys when a bull run turns sideways (Korea and US)
· Korea rests on "narrow bull" days with weak breadth; the US rests on "late bull" days when the index is more than 8.8% above its 200-day line
· The US also rests on rallies while the 200-day line is still falling, and in long bear markets with a fresh one-year low
· US first buys start at half size, and halve again below a falling 200-day line

🔁 Getting back on at 52-week highs
· Korean stop-outs are bought back on the first close at a new 52-week high (only after a bull day)
· The US adds the same new-high signal next to its 20-day-line recovery signal
· A second stop-out on the same stock opens a fresh watch

📈 Adding to big winners
· US holdings add one step at a time as they climb in a bull market
· The two largest KOSPI stocks get a double first buy (up to about 20% per stock)
· The Korean account is split into 15 slots so it can hold more names

🏃 Selling and holding
· Profit stops differ by market (Korea uses the intraday high)
· In the US, stops raised by the holding review are judged only just before the close
· Long-hold proof points are now 20 days / +10% in Korea and 30 days / +20% in the US

🎯 Screening
· The contrarian value trigger is off
· The money-inflow-to-market-cap trigger ranks by ratio, not by amount

📊 ETFs
· /report and /us_report now cover ETFs and ETNs
· /etf answers free-form questions about Korean and US ETFs (no investment advice)

⚙️ Records and operations
· Confirmed sell fills, saved screening inputs for exact replay, and order-book snapshots
· Buy-hold notices now show the actual blocking reason
· A Nasdaq 200-day / 1000-day band alert (information only)

₿ BTC demo
· Close-confirmed holding protection, protection for the remaining position after a reduction, and a cap on breakout entry size (demo account, profitability not proven)

Release notes:
https://github.com/dragon1086/prism-insight/releases/tag/v2.27.0

Software, virtual-operation and research updates; not investment advice.
```
