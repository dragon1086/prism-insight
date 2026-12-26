# Trading Change Review Harness

Use this checklist before changing screening, regime, entry, exit, or position-sizing behavior.
It is a development review harness, not a runtime trading component.

For implementation and deployment, also apply the mandatory change-scope
verification gates in `docs/SERVER_GIT_OPERATIONS_ko.md`. A strategy review or
passing unit tests does not replace real-module integration and safe production
smoke. Report the first scheduled run separately from deployment verification.

## BTC roadmap checkpoint

For BTC work, first read [BTC_ROADMAP_ko.md](BTC_ROADMAP_ko.md).
Record the milestone/task ID, dependencies, acceptance evidence, and rollback scope.
Prioritize unresolved execution/protection defects over parameter optimization.
Do not treat more timeframes, a passing test suite, or a higher backtest return as
proof of live safety or profitability. Use the linked profitability contract.
After work, update the roadmap only where evidence changed; explicitly separate
code/test/deployment/forward-validation states and identify the next task.
Memory stores the pointer and principles, not a competing copy of roadmap status.
This checkpoint adds no runtime process, network query, or LLM call to trading.

## North star: PRISM의 투자 방향 (사용자 정의, 2026-10-04)

모든 매매 변경·검증·보고는 이 방향에 맞는지부터 따진다.

- **오닐식 추세추종.** 평상시에는 손익비를 관리하고, 자산은 **크게 가는 소수 종목**에 의존해 **계단식으로** 성장한다.
- **초분할과 재진입의 목적:** 손실과 낙폭을 관리하면서 **가는 종목을 놓치지 않고 등에 올라타 크게 먹는 것.**
  그래서 프롬프트 프레이밍을 예전보다 적극적으로 쓸 수 있다.
- **거래 빈도의 양면:** 거래가 많아지면 잘 가는 종목을 찾을 확률이 높아지지만, 손익비를 관리해도 손절만 반복되면 계좌가 녹는다.
- **그래서 핵심은 스크리닝과 좋은 종목을 사는 눈의 정확도다.**

검증·보고 때 반드시 볼 지표:
1. 큰 수익 종목 포착률과 그 종목에서 비중을 충분히 키웠는지(증액·재진입 포함), 자산 곡선의 계단 모양
2. 손실·최대 낙폭·회복 기간
3. 거래 빈도와 손절 비용(연속 손절, 손절 누적이 수익을 갉아먹는 정도)
4. 스크리닝·매수 판단의 정확도(후보 대비 진입, 진입 대비 큰 수익 종목 비율)

운영 방식: 사업 동반자처럼 정기적으로 실제 로그(진입·보류·손절·증액·재진입)를 함께 읽고, 이 방향에서 벗어난 부분을
찾아 고친다. 하네스에 빠진 점검이 보이면 이 문서를 보충한다.

## Research lessons ledger

새 전략·트리거·프롬프트 검토 전에 [`RESEARCH_LESSONS_ko.md`](RESEARCH_LESSONS_ko.md)를 읽는다. 이미 결론이 난 질문을
다시 검증하지 않고, 연구를 마치면 결론과 교훈을 그 문서에 남긴다. 코드와 표만 남기는 연구 PR은 만들지 않는다.

## 전제 분해 (제1원리 점검, 사용자 2026-12-26)

우리가 당연하게 여기는 것을 꺼내 사실과 가정으로 가르고, 사실에서 다시 출발해 대안을 찾는 절차다.
KR·US·BTC 공통이며 개발·연구 때만 쓴다. 거래마다 LLM을 부르는 기능이 아니다.

**쓰는 때:** 연구 방향을 새로 잡을 때, 후보가 잇따라 탈락해 막혔을 때, 새 전략이나 큰 구조 변경을 제안할 때,
사용자가 "제1원리로 봐줘", "전제부터 뜯어봐"라고 할 때. 버그 수정, 배포, 매매 한 건의 복기, 이미 등록한 실험의
실행에는 쓰지 않는다.

### 1. 전제를 세 칸으로 나눈다

틀리면 결론이 바뀌는 전제만 3~7개 고른다. 어느 칸인지 애매하면 가정에 둔다.

| 칸 | 들어가는 것 | 함께 적을 것 |
|---|---|---|
| **확인한 사실** | 원장·체결·정산에서 확인한 것, KR·US는 본 실행·BTC는 검증된 재생으로 잰 것, 거래소와 제도의 규칙 | 근거 위치와 잰 범위(시장·기간·국면·도구). 그 범위를 벗어나면 가정이다 |
| **재지 않은 가정** | 책과 관행, 옛 결론을 넓혀 읽은 것, 엔진의 근사, "원래 그렇다"고 여긴 것 | 그 믿음이 어디서 왔는지 |
| **사용자가 정한 원칙** | 북극성, 넘지 않는 선, 위험 한도, BTC 판단 시간축 | 에이전트가 버리지 않는다. 사실과 어긋나 보이면 근거를 붙여 사용자에게 묻는다 |

### 2. 가정마다 두 가지를 묻는다

- **이 가정이 맞다면 반대편에서 누가 왜 돈을 내주는가?** 뒤늦게 따라 사는 사람, 겁에 질려 파는 사람, 어쩔 수 없이
  사고파는 자금(강제 청산·환매·지수 편출입), 펀딩을 내는 쪽처럼 구체적으로 적는다. 그 상대가 앞으로도 있을지,
  비용을 빼고도 남는지까지 본다. 이 믿음을 퍼뜨려 이득을 보는 쪽이 있으면 함께 적는다. 답은 증거가 아니라 가설이다.
  설명이 안 되면 '이유 모름'으로 적는다. 탈락 사유는 아니지만 우연일 가능성을 더 엄하게 확인한다.
  체결·자료·엔진처럼 측정에 관한 가정이면 대신 **틀렸을 때 성적이 어느 쪽으로 부풀거나 줄어드는지**를 적는다.
- **이 가정이 거짓이라면 무엇으로 가장 싸게 드러나는가?** 어떤 결과가 나오면 가정을 버릴지 먼저 적는다.
  KR·US는 기존 기록 → 사전 집계 → 간이 실행 순서로, BTC는 원장과 저장된 응답 대조 → 모델 호출 없는 재생 순서로
  찾는다. 실주문·SHADOW·LIVE는 '작은 실험'이 아니다. 작은 실험은 다음에 볼 곳을 고를 뿐이고, 판정은 KR·US는
  아래 "Research tool boundary", BTC는 `docs/BTC_PROOF_GATES_20261010_ko.md`를 따른다.

### 3. 사실과 원칙만 남기고 대안을 세 개까지 낸다

- 대안마다 서로 다른 가정을 버린다. 하나는 규칙을 더하지 않고 기존 규칙을 빼거나 값만 바꾸는 안으로 한다.
- 대안마다 버린 가정, 돈을 버는 이유, 반증 조건, 첫 실험을 한 줄씩 적는다. 관행이라는 이유만으로 지키지도 버리지도
  않는다. 세 개가 안 나오면 나온 만큼만 적고 억지로 채우지 않는다.
- 내기 전에 연구 기록에서 같은 조건을 이미 쟀는지 대조한다. KR과 US는 따로 나누고, BTC는 롱·숏 대칭성과 기존 수익
  거래 보존을 함께 본다.

끝으로 **가장 먼저 잴 가정 하나와 그 실험**을 고른다. 표는 기존 계획 문서에 남기고, 사용자 보고에는 결론을 뒤집을 만한
가정 한두 개와 다음 실험만 쉬운 말로 적는다. 전제 분해는 판정도 승인도 아니다. 바꾸기로 하면 아래 절차를 그대로 거친다.

## Strategy adoption and fit gate

### 언제 적용하는가

새 전략 접목·전략 혼합/교체·새 트리거·팩터·국면 전환·청산/사이징 규칙 또는 그에
해당하는 매수/매도 프롬프트 변경을 제안하면, 이름이나 명령어와 무관하게 이 절차를
먼저 적용한다. KR·US·BTC에 공통이며 개발 시 검토 절차다. 거래마다 LLM을 호출하거나
새 분류기·모니터링 cron·자동 전략 전환을 설치하는 지시가 아니다.

출발점은 사용자가 2026-09-15 제공한 책 사진의 세 가지 질문이다. 아래는 원문 인용이
아닌 프로젝트 적용 요약이며, 사진만으로 책 제목·저자를 확인한 것으로 취급하지 않는다.

### 1. 잠깐 통하는 방법을 영구 규칙으로 바꾸는 것은 아닌가?

- 무엇이 수익 기회를 만들고, 어떤 시장/기간에서 유효하며, 무엇이 나오면 가설이 틀렸는지
  먼저 쓴다. 최근 한 종목의 손절·급등·짧은 연승만으로 전체 전략을 바꾸지 않는다.
- 일시적 시장 변화, 반복되는 국면 의존성, 지속적인 구조 변화라는 설명을 구분한다.
  유효 기간을 사후 수익률에 맞춰 고르거나 부진 구간을 빼지 않는다.
- 같은 데이터 시점·비용·체결 가정으로 기존 전략과 비교하고, 시간 순서 검증과 별도
  holdout을 둔다. 다른 트리거/국면의 반례와 최고 수익 사례 제거도 확인한다.

### 2. 기존 전략과 실제로 함께 운용할 수 있는가?

- 기존 전략의 핵심 가정·보유 기간·진입/청산·위험 한도를 먼저 기록한다. 신규 규칙이
  이를 보완하는지, 대체하는지, 충돌하는지 설명한다. 트리거(발견 이유)와 그 시점의
  진입 형태를 혼동하거나, 같은 근거를 여러 단계에서 중복 가점/차단하지 않는다.
- 예를 들어 추세 추종에 가까운 저항선 즉시 익절을 결합하거나, 변동성에 맞춰 손절을
  넓히면서 기존 수량을 유지하면 원래의 수익/위험 구조를 바꿀 수 있다. 이름만 다른
  지표를 추가하는 것으로 그 충돌이 해결되지는 않는다.
- 사용자가 감당할 수 있는 손실·낙폭·보유 기간·매매 빈도와 수동 개입 부담을 고려한다.
  자동화 시스템에는 같은 기준을 위험 예산·포지션 한도·관측/운영 비용으로 명시한다.
  중요 제약이 확인되지 않았으면 기존 한도를 보존하고 더 큰 위험을 임의 승인하지 않는다.
- 단순 추가안뿐 아니라 기존 유지, 문제 부분만 수정, 대체안, 별도 실험 레인도 비교한다.
  무조건 전략을 섞거나 늘리는 것을 개선의 기본값으로 삼지 않는다.

#### 필수: 종목 스크리닝과 매매 에이전트의 실제 연결 궁합

개념적으로 “우리 전략과 잘 맞는다”는 설명만으로 통과시키지 않는다. **실제 코드와
프롬프트를 함께 읽고, 스크리닝 → 보고서 입력 → BUY 판단 → 결정론적 게이트 →
주문·사이징 → SELL·보유 관리**까지 같은 후보가 어떻게 처리되는지 추적한다.
프롬프트만 읽거나 스크리닝 함수 하나만 시험한 뒤 전체 궁합을 확인했다고 하지 않는다.

- **실제 경로 확인:** KR `trigger_batch.py`, US `prism-us/us_trigger_batch.py`에서
  대상 트리거·랭킹·후보 cap·보충·fallback을 확인한다. `cores/agents/trading_agents.py`와
  `prism-us/cores/agents/trading_agents.py`, 양국 tracking agent, 공통 buy gate·regime·
  주문 예산·손절/추세 청산 경로까지 이어서 본다.
  기본 트리거뿐 아니라 매크로/역발상·파일럿·보유 종목·복구 경로 등 적용되는 분기도 확인한다.
  BTC는 없는 주식 스크리닝을 가정하지 말고 해당 신호 생성→실제 실행/보유 관리 경로를 따른다.
- **같은 매매를 가정하는가:** 진입 형태·보유 기간·시장 국면·확정봉/장중값·가격 기준시각·
  목표가·지지/저항·ATR·손절 floor·위험 예산·익절/추세 추종의 의미를 비교한다.
  예를 들어 스크리닝은 돌파 후보를 선호하면서 BUY는 가까운 고점만 목표로 삼고 SELL은
  장기 추세를 보유하는 조합이라면, 의도한 역할 분담인지 경제적 모순인지 근거로 설명한다.
- **데이터와 권한이 이어지는가:** 필드명/단위/자료 기준일, 전달 누락, 컬럼 대소문자,
  score/RR의 출처, fallback과 최종 override 순서를 확인한다. 동일 팩트를 공유하거나
  같은 계산을 재사용할 수 있는지 검토한다. 기관 보유량을 당일 순매수로 읽거나,
  없는 목표·손절·손익비를 가공 값으로 채우지 않는다. MISSING은 미확정으로 보존한다.
- **중복 보상·제재가 없는가:** 같은 근거가 랭킹·LLM 점수·하드 게이트에서 반복 반영되는지,
  손절폭 확대가 주문 수량/총위험에 반영되는지 확인한다. 단계마다 역할과 최종 판단 권한을
  명시하며, 한 단계 수정이 다른 단계의 점수 척도·순서·임계값을 바꾸는지도 검증한다.
- **같은 후보로 양방향 검증:** 유지돼야 할 정상 후보와 거절돼야 할 반례를 고정해 실제
  전달 경로를 시험한다. 스크리닝에서 이미 알 수 있었던 이유로 비싼 분석 뒤 탈락하는 낭비와,
  뒤 단계에서만 확보하는 사업/이벤트 근거로 합리적으로 탈락하는 경우를 구분한다.
  판단 시점의 입력이 없으면 사후 복원으로 일치했다고 주장하지 않는다.
- **쌍으로 수치 확인(사용자 2026-12-05):** 스크리닝과 매수 판단은 강결합이다. 어느 한쪽을 바꾸면 반대쪽도 같은
  작업에서 검토한다. 트리거별로 후보 수 대비 매수 승인 비율과 탈락 사유 분포(재무·추세·손익비/목표가·신호 수)를 변경 전후로
  비교하고, 한 트리거의 후보 대부분이 한 관문에서 탈락하면(예: 하락 종목을 뽑는 트리거와 50일선 아래 매수 금지) 어느 쪽을
  고칠지 사용자와 정한다. 승인 비율을 맞추려고 관문을 임의로 풀지 않는다.
- **결론을 기록:** 각 단계의 코드 위치·정책 버전·조건/입출력·최종 권한, 의도한 차이,
  발견한 모순/결측, 수정 위치와 양방향 검증 결과를 기존 계획에 남긴다. 확인하지 못한 경로는
  미확인으로 표시한다. 이 비교를 통과하지 못하면 “궁합 검토 완료”로 표시하지 않는다.

목표는 **같은 근거와 매매 전제를 사용하되 각 단계의 역할을 유지하는 것**이다.
스크리닝과 BUY가 항상 같은 결론을 내리게 하거나, 모든 검사를 앞 단계에 복제하거나,
그 차이를 메우려고 스크리닝 LLM을 자동 추가하라는 뜻이 아니다. 전 경로를 검토하되
수정은 필요한 계층에 한정하고, 다른 계층의 보존/상호작용을 검증한다.

### 3. 몇 달 뒤 성과가 나빠지면 원인을 구분할 수 있는가?

- **새 규칙의 영향 / 동시 발생한 시장 국면 변화 / 시장의 구조 변화 / 데이터·집행 오류**를
  별도 가설로 둔다. “최근 안 먹힌다”는 이유만으로 어느 하나를 원인으로 확정하지 않는다.
- 변경 전 기준선·버전·판단 당시 입력·변경 위치를 보존하고, 가능한 경우 같은 후보에
  기존/신규 판단을 주문 없이 병행 비교한다. 실험 없이 관측된 차이를 인과 효과로 부르지 않는다.
- 한 번에 한 의사결정 계층을 바꾸고, 시도한 후보/임계값 수를 기록한다. 표본·결측·실행
  증거가 부족하면 불충분으로 남기며, 지표·프롬프트·손절을 동시에 바꿔 원인을 숨기지 않는다.
- 시장이 원래 상태로 돌아왔을 때의 **기존 전략 복귀 조건**, 신규 규칙의 중단/유지 조건,
  최소 관측 기간과 허용 위험을 **결과를 보기 전에** 정한다. 기준이 충족돼도 운영 전환은
  기존 승인 절차를 따른다. 최근 손익에 따라 매번 왕복하는 규칙 변경을 자동화하지 않는다.

### 구현 전 남길 최소 검토 기록

기존 계획/실험 문서에 다음 여섯 항목을 간결하게 남긴다. 별도 상주 시스템은 만들지 않는다.

1. 변경 유형: 순수 오류 수정 / 경제적 의사결정 변경 / 둘 다. 범위와 기준선 버전.
2. 신규 가설의 작동 이유·유효 국면·반증 조건.
3. 기존 전략과의 보완/충돌, 사용자 위험 제약과 운영 부담. 위 스크리닝↔매매 에이전트
   단계별 비교와 근거 코드 위치·의도한 차이·모순·미확인 항목을 포함한다.
4. 동일 조건 비교·반례·시점성·holdout·필요 표본 및 비용/집행 가정.
5. 부진 원인 구분 방법, 유지·중단·복귀 조건과 관측 종료 시점.
6. 현재 결론과 근거: 기존 유지/보류/사전등록 비교/SHADOW 검토/LIVE 검토 중 무엇인지.
   새 SHADOW/LIVE 활성화는 기존 하네스와 사용자 승인 조건을 우회하지 않는다.

**오류 수정과의 경계:** 전송 수량과 원장 불일치, API 열 구조, 잘못된 경보 채널처럼
입증된 구현 결함은 해당 회귀와 안전 검증으로 바로 고친다. 그 결함을 그대로 유지하는
것을 “기존 전략 보존”이라고 부르지 않는다. 반대로 손절·비중·선발 기준을 실질적으로
바꾸면서 단순 버그 수정이라는 이름으로 이 검토를 건너뛰지도 않는다.

## Prompt framing and logical-consistency review (LLM 매매 프롬프트 변경 시 필수)

BUY/SELL/보유 점검 프롬프트를 바꾸거나 부록을 추가할 때마다 적용한다. 사용자 요청
(2026-10-03): 프레이밍의 중요성을 하네스에 명시하고, 업데이트할 때마다 기존 프롬프트와의
논리 모순을 찾아 해결하며, 모순은 사용자와 함께 결정한다.

### 프레이밍은 방향을 정한다

- 같은 게이트라도 프레이밍이 재량 판단의 기울기를 바꾼다. 기존 예: 약세 국면은
  리스크 관리(분산일 Kill Switch로 한 단계 보수화), 강세 국면은 기회비용("다음 기회는
  없다", parabolic "풀 가동"), 초분할 진입은 정찰병 진입(오류 비용 비대칭: 틀린 진입은
  작게 잘리고 놓친 진입은 되돌릴 수 없으므로 불확실성은 미진입이 아니라 비중이 처리).
- 새 프레이밍은 **기준 안의 재량 판단**(경계선 점수, 근거 해석, "확인 후" 류 회피)에만
  작용하게 쓰고, 바뀌지 않는 게이트·floor·손절 규칙을 같은 블록에 명시한다. 게이트를
  우회하는 수단으로 프레이밍을 쓰지 않는다.
- 프레이밍은 그것이 맞는 조건에서만 붙는 가장 좁은 층(예: 초분할 LIVE일 때만 붙는
  per-report 부록)에 둔다. 다른 종목·모드의 프롬프트는 바이트 동일하게 유지한다.

### 프롬프트를 프로그램처럼 펼쳐 모순을 찾는다

1. 실제 조립 순서를 펼친다: 공유 instruction → instruction에 붙는 계약(출력·근거, 수급,
   보고서 깊이, 결정 입력, 문체) → per-report 메시지(포트폴리오·트리거·팩트·일지·보고서)
   → per-report 부록(시장 증거, 초분할 기준·프레임, add_plan, 업종 블록, 음수 자본 F2 등).
2. 각 규칙을 "조건 → 결과"로 적고, 같은 항목을 두 곳 이상이 말하면 어느 쪽이 우선인지
   확인한다. 부록이 공유 규칙을 덮어쓰면 부록 안에 "무엇을 대신하는지"를 명시한다.
3. 점검 목록(2026-10-03에 실제로 발견된 유형):
   - 새 구조가 기존 전제를 거짓으로 만든다 (초분할 vs 시스템 제약 "분할매매 불가·올인/올아웃").
   - 결정 규칙·점수·스키마 값이 서로 다르다 (부록 min_score 5 vs 매트릭스·JSON 예시값,
     buy_score vs effective_score, 부록 결정 규칙에서 손익비·모멘텀 조건 누락).
   - 죽은 경로 (강세장 F 1개 미달 보완 경로 vs 채점표 "펀더 미달 = 1~2점";
     "3~4점 진입 검토" vs 매트릭스 모멘텀 1개+ 요구).
   - 사유의 전제가 다른 규칙 때문에 거짓이다 (옛 단독 사유 1 "지지선 -10%면 손절 불가"(2026-11-11 삭제됨) vs
     손절 규칙 "최대 손절폭과 지지선 중 타이트한 쪽").
   - 목표·청산 모델 불일치 (강세 국면 목표 도달 = trailing 전환인데 손익비는 그 목표를
     수익의 끝으로 계산, 초분할에서는 그 저항 돌파가 증액 조건).
   - 새로 쓴 부록 자체의 자기모순 ("바뀌지 않는 것" 목록과 예외 규칙의 충돌).
4. **방향이 갈리는 해결(완화 vs 강화, 경로를 살림 vs 닫음)은 사용자에게 묻고 함께
   결정한다.** 선택지마다 실제 사례·데이터(있으면)와 경제적 영향을 붙인다. 경제적 효과가
   없는 표현 정리만 바로 고친다.
5. 해결 위치는 가장 좁은 층을 우선한다. 공유 instruction을 고치면 리뷰된 프롬프트 해시
   테스트를 갱신하고 날짜·이유 주석을 남긴다.
6. 같은 후보 A/B(운영 서버, DB 복사본, 주문 없음, 같은 시각 같은 입력)로 기존/신규
   판단을 비교해, 게이트 종목의 결정은 그대로이고 의도한 재량 판단만 바뀌는지 확인한다.
7. 발견한 모순·결정·A/B 결과를 PR 본문과 위 "최소 검토 기록" 3번 항목에 남긴다.

### 왜 놓쳤나 (2026-10-10 SELL 프롬프트 점검) — 추가 의무

10/3에 이 절이 생겼지만 SELL 프롬프트에 모순 6개가 남아 있었다. 그중 "분할매매 불가 vs 초분할"은
위 점검 목록의 첫 사례 그대로였다(BUY만 고치고 SELL은 안 봄). 원인과 추가 의무:

8. **프롬프트 ↔ 코드 대조.** 바꾼 문장만 기존 문장과 비교하면 코드가 실제로 하는 일과의 모순을 못 본다
   (SELL 지침 "trailing은 종가 기준"은 `tools/trend_exit_seller.py`의 종가 확인과 맞지만, AI가 trailing 수준을
   손절가로 올리면 장중 하드스탑이 실행한다는 사실이 빠져 있었고 "trailing > 현재가면 매도"가 장중 매도를 지시했다.
   "−5~−7% 1일 유예" vs 장중 하드스탑 자동 실행, 횡보 "−3~5%" vs 국면 블록·코드 ×0.95 "이보다 좁게 잡지 마라").
   코드를 볼 때는 실행 경로 전체(배치 매도·하드스탑 루프·추세 이탈 루프)를 확인한다. 한 함수만 보고 단정하지 않는다.
   실행 시각도 대조한다: 운영의 '장 마감'은 실제 종가가 아니다(AI 매도 판단 KR 14:46 시작·실제 판단 15:00경, US 14:30 ET 시작·실제 판단 14:50 ET경(원장 2026-10-28~11-10 기준), 추세 이탈 마감 점검 KR 15:10~15:25·US 15:50~15:59 ET). 프롬프트에 '종가'·'마감'을 쓰면 판단 시점에 그 값이 있는지 확인한다. 오후 판단(스크리닝·매도)은 그 시점 가격을 오늘 종가로 간주한다(사용자 결정 2026-10-30). 오전 판단에서 전일 종가를 오늘 고점으로 만든 라인과 비교하지 않는다(LLY).
   프롬프트가 말하는 숫자·실행 방식(손절·trailing 폭·활성화·국면)은 코드 상수와 맞추고, 맞는지를
   테스트로 고정한다(`tests/test_sell_prompt_consistency.py` 방식: 코드 상수를 import해 프롬프트와 비교).
9. **형제 프롬프트 전수 점검.** 한 프롬프트에서 모순 유형을 찾거나 고치면 같은 유형을 BUY·SELL·재진입 재점검
   × KR·US × ko·en 전부에서 grep으로 찾는다. 한 곳만 고치면 같은 모순이 다른 곳에 남는다.
10. **주기 점검.** 프롬프트는 작은 PR이 쌓이며 어긋난다. 변경이 없어도 2주 점검마다 SELL·BUY 프롬프트를
    1~3번 방식으로 다시 펼쳐 모순을 찾고, 결과를 점검 기록에 남긴다.
11. 추가된 점검 유형: 지침 안의 "단일 기준(이 단계에서만 매도)"과 다른 곳의 재량 매도 문구(시장 충격·
    기회비용·리밸런싱)의 충돌, 같은 값의 범위 표기 불일치(−8% vs −8~10%), 시스템 값이 주어지는데 AI에게
    직접 판정하라는 단계(옛 SELL 0단계 국면 자체 판정, 2026-11-11 삭제됨).

## Review lenses

- **William O'Neil / CAN SLIM**: market direction, leadership, accumulation versus
  distribution, proper entry, and cutting losses without truncating winners.
- **Mark Minervini**: trend template, volatility contraction, extension and
  climax risk, and precise entry quality.
- **Stanley Druckenmiller**: regime, liquidity, macro inflection, and whether the
  rule fits the current market rather than only a long-term trend label.
- **Warren Buffett**: business quality, durability, valuation, and the risk of a
  price-only signal selecting a weak underlying business.
- **Quant risk manager**: sample size, expectancy, profit factor, drawdown,
  parameter sensitivity, multiple testing, and out-of-sample stability.
- **Systems reviewer**: operational simplicity, deterministic behavior,
  observability, rollback, and failure modes across KR and US pipelines.

The lenses challenge a proposal; persona consensus does not replace production
data or a falsifiable test.

## Required sequence

1. **State the contract and scope.** Name the market, trigger, regime, and
   behavior the rule is supposed to identify. For strategy adoption or economic
   rule changes, complete the six-item adoption/fit record above first.
2. **Reproduce with production evidence.** Join the decision with its market,
   candidate, entry, exit, and outcome context. Separate code versions where
   possible.
3. **Try to falsify the proposal.** Check the same pattern in other triggers,
   regimes, and profitable counterexamples before calling it universally bad.
4. **Compare smaller alternatives.** Consider no change, logging only,
   screening-only, deterministic gate, and prompt guidance in that order.
5. **Change one decision layer.** Do not encode the same penalty in screening,
   a buy gate, and an LLM prompt unless each layer has a distinct measured job.
   For any LLM trading-prompt change, run the prompt framing and
   logical-consistency review above and decide direction-splitting
   contradictions with the user.
6. **Protect both sides with tests.** Add one rejected counterexample and one
   valid retained example. Verify unrelated triggers remain unchanged.
7. **Make the effect observable and reversible.** Log a stable reason code,
   preserve enough identifiers for later outcome analysis, and keep rollback
   to one small code change or feature flag.
8. **Keep the research engine in step (user rule 2026-11-18).** The full-ops
   research engine (local `tasks/research-20261117/full-ops/`, `acct4.py` +
   `FIDELITY_CHECKLIST_ko.md`) is the baseline for strategy research and copies
   production rules. When a change alters first size, adds, pyramid rows,
   re-entry, sell lines, slots, batch times or a LIVE flag, update the engine
   in the same task, rerun its `revalidate.sh` until the scorecard passes, and
   update `tests/test_research_engine_contract.py`. Research run on an engine
   that lags production is not evidence.
9. **Judge with the main engine only (user rule 2026-12-10).** Which research
   tool may answer which question, and the sync contract for a simplified
   engine, are in "Research tool boundary" below.

## Research tool boundary (user rule 2026-12-10)

What a number may be used for depends on the tool that produced it.

| Tool | What it is | Use it for | Never for |
|---|---|---|---|
| **Main run** | The full-ops engine end to end (candidates → positions → account with slots, sector cap, adds, re-entry and every LIVE gate) on the current baseline, every clone and seed, with pre-registered criteria and a clean random control | Adopt / reject verdicts, anything put to the user for a decision, the evidence for a production change, performance figures shown to the user or in a document, era and regime robustness | — |
| **Small run** | The same engine and baseline with fewer clones or seeds and no control | Choosing which candidates and variants go to a main run, direction hints, diagnosing a main-run result | A verdict in either direction, user-facing performance figures |
| **Pre-count** | Signal- or position-level counts with no account, from the engine's own position files or bars: cases a rule touches, their win rate, average win, average loss and share of big winners, how many decisions a rule would flip | Dropping an idea before engine time is spent; closing an idea whose rule flips almost no decisions (a counted fact) | An account-level effect, in sign or size |

A **simplified engine** (separate code that re-implements part of the rules) is
allowed only for a question the main engine cannot run at all, such as a period
it has no data for. It is a twin of production under the same contract as the
main engine (step 8):

1. it reads rule values from the engine baseline (`ops_now.py`), not from
   hand-copied constants;
2. its header lists every production rule it leaves out;
3. `revalidate.sh` compares it with the main engine on the period both cover
   and records the gap;
4. a production rule change updates it in the same task.

If any of the four is missing it is **out of sync**: label it so and keep its
numbers out of reports and decisions. A period the main engine does not cover
yet stays unknown (`MISSING`), not filled from an out-of-sync tool. When the
same question comes back, extend the main engine's data instead of running the
simplified engine again.

- A rule that competes for slots, money or the sector cap (a new buy type, more
  signals, sizing, swaps, caps) is judged by a main run only. A tool without
  that contention can get the sign wrong: on 2026-12-10 a simplified engine and
  the main engine gave opposite signs for the same idea.
- Do not combine numbers from different tools into one score.
- When tools disagree the main run wins; record the disagreement in the engine's
  `FIDELITY_CHECKLIST_ko.md`.
- A number that is not from a main run carries the tool's name where it is
  reported. Introduce a tool the user has not heard of in one line, with what it
  leaves out.
- A rule approved by an LLM in production still needs an LLM replay; this
  section does not replace that.


## Backtest trust report (user rule 2026-12-10)

Profitability is one axis of the research. The second is whether its numbers can be
trusted: is the backtest the production logic, and does the result still hold when the
account is large. Every backtest is designed and reported against the indicators below.
This section defines the indicators and the reporting rule; measured values, dates and
sources are kept with the research record (the trust scorecard).

| Indicator | Question | Measured by |
|---|---|---|
| **T1 Rule parity** | Does the engine run the production rules? | `tests/test_research_engine_contract.py`, the seed-by-seed difference of `revalidate.sh`, open items of the engine's fidelity checklist, the production commit the engine reads |
| **T2 Screening reproduction** | Does the engine pick what production picked? | Share of real buys and real candidates found among engine candidates on the same day, per market and batch; share of real trades whose trigger kind the engine has |
| **T3 AI decision reproduction** | How is the LLM's part represented? | Share of the tested period judged by stored LLM replays versus frequency draws; replay agreement with real decisions; repeat agreement on the same input; seeds and clones behind the draws |
| **T4 Data bias** | Could the data flatter the result? | Point-in-time universe and market cap or not, delisted names present or not, look-ahead audit, total-return index in comparisons |
| **T5 Fill and cost assumptions** | Are fills and costs those of real trading? | Assumed versus real fill price for buys and stop sells, cost per round trip, the fill assumption the result is most sensitive to |
| **T6 Out-of-sample** | Does it hold where the rules were not tuned? | Periods and regimes not used to design the rule, forward comparison of live trades with the engine since the rule freeze date, number of variants tried for the question |
| **T7 Run reproducibility** | Can someone else get the same number? | Same seeds give identical outputs; code commit, data snapshot dates, switches and logs recorded with the run |
| **C1 Size against liquidity** | How big is an order against the market? | One slot divided by the 20-session median traded value at each account size (median, share above 10 %) |
| **C2 Return kept at size** | What is left of the return as the account grows? | Money replay of the engine rows with a participation cap and an impact model, coefficient range stated |
| **C3 Execution at size** | Is the plan filled, and how long do sells take? | Filled share of planned size, share of sells needing two sessions or more, longest sell |
| **C4 Impact calibration** | Is the impact model measured or borrowed? | Calibrated on real fills or recorded order books, or stated as uncalibrated |
| **C5 Concentration and legal limits** | Does size break a limit? | Largest position and sector share, distance to the 5 % large-holding report, single-name concentration |

Rules:

1. **Design.** Before running a backtest, name the indicators its conclusion depends on
   (a re-entry change on re-entry reproduction, a screening change on T2, a sizing change
   on C1-C3) and read their current values. A conclusion that rests on an indicator that is
   weak or unmeasured is reported as provisional.
2. **Report.** Every backtest result put to the user carries a short "백테스트 신뢰도" block:
   the indicators that matter for that result with value and date, the weakest first, and
   whether the figures are for a small account or include size. Three to six lines; the
   full scorecard stays with the research record.
3. **Unmeasured stays unmeasured.** An indicator without a measurement is written "미측정",
   never as passed. A value older than the last change to what it measures carries its date.
4. **Keep it current.** A change that moves an indicator (an engine switch, a data source, a
   fill assumption, a production rule the engine copies) updates the scorecard in the same
   task. The two-week review lists what is still unmeasured (`docs/TWO_WEEK_REVIEW_ko.md` 4.2).
5. **Simulated is not realized.** Money replays and virtual ledgers are simulations and are
   never added to, averaged with or chained to live results.

## Turn close (user rule 2026-12-21)

Every KR/US trading or research turn ends by turning its result into the next step toward
beating the market, so each answer gives the user something to steer by. The result itself
stays in the body; this block says only what changed and what comes next. In Korean:

```
**이번에 알게 된 것** — 생각이 바뀐 것 1~2개: 전에는 어떻게 봤고, 어떤 숫자(무엇으로 쟀나) 때문에 바뀌었나. 확신(낮음·중간·높음)과 뒤집힐 조건.
**시장 이기기에 주는 뜻** — 북극성의 어느 축이 움직였나(큰 수익 종목 포착·비중, 손절 비용·낙폭, 스크리닝 정확도, 백테스트 신뢰·운용 규모). 시장별로.
**다음 개선 1순위** — 이 발견으로 다음에 바꾸거나 잴 것 하나, 판정 도구(본 엔진·AI 재생)와 성공 기준.
**정해 주실 것** — 방향이 갈리는 질문 하나. 없으면 이 줄을 뺀다.
```

Rules:

1. **What changed, not what happened.** A finding is a belief that moved, with the number
   that moved it and what measured it. With no new finding, write "새로 안 것 없음"; never invent one.
2. **Check the record before proposing.** Before naming the next improvement, search the
   research lessons and the research index for the same question. If it was closed, say
   where and pick another; reopen only with new evidence.
3. **One next step.** Name the single best next improvement. Other profit ideas found in the
   turn go to the research queue as one line each.
4. **Short turns stay short.** A status check, fact question or deployment turn carries only
   the next-improvement line, or nothing if there is none.
5. **Corrections are marked.** A finding that reverses an earlier conclusion, including an
   earlier turn close, is labeled "정정".
6. **A proposal is not approval.** Production changes, SHADOW and LIVE named in a turn close
   still need the user's explicit approval.

## Gotcha: local evidence is not a global gate

A pattern that is harmful inside one trend-following trigger can be profitable
inside reversal, breakout, or capital-inflow triggers. Never promote a single
trade, candle shape, or trigger-local result into a global hard gate or prompt
penalty until cross-trigger and cross-regime counterexamples have been tested.

Prefer a narrow trigger-contract repair when it explains the failure. Expand
the rule only after a larger, version-aware sample shows the same effect.
