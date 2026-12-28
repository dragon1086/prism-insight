# PRISM-INSIGHT 실시간 트레이딩 시그널 구독 가이드

PRISM-INSIGHT의 AI 기반 실시간 매매 시그널을 GCP Pub/Sub을 통해 받아볼 수 있습니다.

## 📋 개요

- **무료 제공**: PRISM-INSIGHT 측 비용 없음
- **실시간 스트림**: 매수/매도 시그널을 즉시 수신
- **커스터마이징 가능**: 받은 시그널로 자체 로직 구현 가능
- **샘플 코드 제공**: Python 예제 코드 포함

## 💰 비용 안내

### PRISM-INSIGHT 측
- 무료 (Topic 운영 비용은 PRISM-INSIGHT가 부담)

### 구독자 측 (본인 GCP 프로젝트)
- **GCP Pub/Sub 요금**: https://cloud.google.com/pubsub/pricing
- **무료 할당량**: 월 10GB까지 무료
- **예상 비용**: 시그널이 적어 대부분 무료 범위 내

## 🚀 빠른 시작

### 1. GCP 계정 및 프로젝트 생성

1. GCP 계정이 없다면: https://console.cloud.google.com (무료 계정 가능)
2. 새 프로젝트 생성:
   - 프로젝트 이름: 원하는 이름 (예: `my-prism-subscriber`)
   - 프로젝트 ID 기록: `my-prism-subscriber-12345`

### 2. Pub/Sub API 활성화

```bash
# gcloud CLI 설치되어 있다면
gcloud services enable pubsub.googleapis.com --project=MY_PROJECT_ID

# 또는 웹 콘솔에서
# GCP Console → API 및 서비스 → 라이브러리 → "Cloud Pub/Sub API" 검색 → 사용
```

### 3. 구독(Subscription) 생성

#### 방법 A: gcloud CLI 사용 (권장)

```bash
# 프로젝트 설정
gcloud config set project MY_PROJECT_ID

# 구독 생성
gcloud pubsub subscriptions create my-prism-signals \
  --topic=projects/galvanized-sled-435607-p6/topics/prism-trading-signals \
  --project=MY_PROJECT_ID

# 구독 확인
gcloud pubsub subscriptions list
```

#### 방법 B: GCP 웹 콘솔 사용

1. https://console.cloud.google.com/cloudpubsub/subscription/list
2. "구독 만들기" 클릭
3. 구독 ID: `my-prism-signals` (원하는 이름)
4. "Cloud Pub/Sub 주제 선택" 클릭
5. "다른 프로젝트의 주제 입력" 선택
6. 입력: `projects/galvanized-sled-435607-p6/topics/prism-trading-signals`

   **개발 중 테스트를 위한 토픽도 따로 있습니다. 처음엔 이 토픽 사용 권장드립니다 (prism-trading-signals-test)**

7. 전송 유형: Pull
8. "만들기" 클릭

### 4. 서비스 계정 생성 및 키 다운로드

1. https://console.cloud.google.com/iam-admin/serviceaccounts
2. "서비스 계정 만들기" 클릭
3. 이름: `prism-subscriber`
4. 역할: "Pub/Sub 구독자" 선택
5. 완료 후 서비스 계정 클릭
6. "키" 탭 → "키 추가" → "새 키 만들기"
7. JSON 선택 → 생성
8. 다운로드된 JSON 파일 안전하게 보관

### 5. 예제 코드 실행

#### Python 환경 설정

```bash
# 저장소 클론
git clone https://github.com/your-repo/prism-insight.git
cd prism-insight

# 가상환경 생성 (권장)
python -m venv venv
source venv/bin/activate  # Windows: venv\Scripts\activate

# 패키지 설치
pip install google-cloud-pubsub python-dotenv
```

#### 환경 변수 설정

`.env` 파일 생성:
```bash
GCP_PROJECT_ID=MY_PROJECT_ID
GCP_PUBSUB_SUBSCRIPTION_ID=my-prism-signals
GCP_CREDENTIALS_PATH=/path/to/downloaded-key.json
```

#### 구독자 실행

```bash
# 테스트 모드 (실제 매매 X)
python examples/messaging/gcp_pubsub_subscriber_example.py --dry-run

# 실제 매매 모드 (주의!)
python examples/messaging/gcp_pubsub_subscriber_example.py
```

## 📊 수신되는 데이터 형식

### 매수 시그널 (BUY)

```json
{
  "type": "BUY",
  "ticker": "005930",
  "company_name": "삼성전자",
  "price": 82000,
  "timestamp": "2025-01-15T10:30:00",
  "target_price": 90000,
  "stop_loss": 75000,
  "investment_period": "단기",
  "sector": "반도체",
  "rationale": "AI 반도체 수요 증가",
  "buy_score": 8,
  "source": "AI분석",
  "trade_success": true,
  "trade_message": "매수 완료",
  "position_fraction": 1.0
}
```

`position_fraction`은 이번 진입이 1슬롯 중 차지하는 비중입니다(0~1). 일반 진입은 1.0, 반등 시험매수는 0.5,
초분할(B3) 진입은 0.30~0.80입니다. 자동매매 구독자는 `매수금액 = 본인 1슬롯 금액 × position_fraction`으로
주문하십시오(예제 구독자는 이미 반영). 이 필드가 없는 과거 메시지는 1.0으로 취급합니다. 매도는 보유 수량
전량 기준이며 `sell_denominator`를 그대로 따릅니다.

재진입 매수(재진입 v3)는 일반 BUY와 같고, 구분용으로 `"entry_kind": "REENTRY"`와
`"reentry": {"signal": "REBREAK|RETEST|SHAKEOUT_RECLAIM", "attempt": 1, "max_attempts": 3, "level": 11950}`가
붙습니다. 비중은 똑같이 `position_fraction`으로 정합니다.

### 추가 매수 시그널 (ADD, 2026-10-05~)

초분할 보유 종목에 증액 시나리오가 확인되어 비중을 늘릴 때 보냅니다. **BUY가 아니라 별도 타입**이므로, 이 타입을
모르는 기존 구독자는 로그만 남기고 주문하지 않습니다(1슬롯 신규 매수로 오인하지 않음).

```json
{
  "type": "ADD",
  "ticker": "005930",
  "company_name": "삼성전자",
  "price": 10200,
  "source": "Micro-split add",
  "timestamp": "2026-10-05T10:35:00",
  "market": "KR",
  "signal_id": "3f1c…",
  "position_id": "legacy:KR:123",
  "allocation_before": 0.5,
  "allocation_after": 0.8,
  "delta_fraction": 0.3,
  "limit_price": 10200,
  "stop_loss": 9300,
  "scenario_type": "breakout",
  "acceleration": false,
  "trade_success": true,
  "trade_message": "",
  "ticker_allocation_before": 0.5,
  "ticker_allocation_after": 0.8,
  "ticker_rows": 1
}
```

- `ticker_allocation_before/after`, `ticker_rows`(2026-11-08~): 피라미딩으로 한 종목을 최대 3칸(행)까지 가질 때
  그 종목 전체 비중(슬롯)과 칸 수입니다. 증권사 잔고는 종목 합계만 보이므로, 크기 상한은 이 합계로 비교하십시오.
  없거나 이상한 값이면 `allocation_after`와 1칸으로 보십시오.
- `delta_fraction`은 1슬롯 기준 증가분입니다(`position_fraction`과 같은 기준). 따라 사려면
  `매수금액 = 본인 1슬롯 금액 × delta_fraction`.
- 이미 보유한 종목에만 적용하십시오. 보유하지 않은 종목의 ADD로 새 포지션을 열면 안 됩니다.
- `signal_id`는 증액마다 고유합니다. 재시작·재전달로 같은 ADD를 두 번 사지 않도록 처리 여부를 기록하십시오.
- 예제 구독자의 규칙: 보유 중일 때만, 본인 보유 평가액이 `ticker_allocation_after × 1슬롯`(없으면 `allocation_after`)과
  `ticker_rows`슬롯을 넘지 않도록 줄여서,
  `signal_id`당 한 번(주문 전에 `runtime/subscriber_add_signals.jsonl`에 기록), 정규장에서만, 지정가·예산 엄수로
  매수합니다. 끄려면 `.env`에 `SUBSCRIBER_FOLLOW_ADDS=false`.
- `above_slot: true`가 붙은 ADD는 1슬롯을 채운 뒤 그 위에 더 사는 증액입니다(`allocation_after`가 1을 넘을 수
  있고 최대 1.5). 이 ADD는 `매수금액 = 본인 1슬롯 금액 × delta_fraction` 그대로 사십시오. 보유 평가액과 목표의
  차이로 계산하면 이미 오른 가격으로 평가되어 실제보다 훨씬 적게 사게 됩니다. 이 표시를 모르는 구독자는
  `allocation_after`가 1을 넘는 ADD를 건너뛰면 됩니다(예제 구독자의 이전 동작).
- 손절가 변경(주도주 손절가를 매수가로 옮김, AI 손절가 상향)은 시그널로 보내지 않습니다. 손절은 PRISM이 SELL
  시그널로 알려 주므로 구독자는 SELL만 따르면 됩니다.

### 일부 매도 시그널 (TRIM)

보유 종목의 일부만 팔고 나머지는 계속 보유할 때 보냅니다(예: 한 종목이 전체에서 차지하는 비중이 한도를 넘어
넘은 만큼만 매도). **SELL이 아니라 별도 타입**이므로, 이 타입을 모르는 기존 구독자는 로그만 남기고 주문하지
않습니다(전량 매도로 오인하지 않음). 남은 수량은 이후의 SELL이 정리합니다.

```json
{
  "type": "TRIM",
  "ticker": "NVDA",
  "company_name": "NVIDIA",
  "price": 500.0,
  "source": "Partial sale",
  "timestamp": "2026-12-28T11:20:00",
  "market": "US",
  "signal_id": "9a2e…",
  "position_id": "legacy:US:123",
  "sell_fraction": 0.2,
  "reason": "WEIGHT_CAP_TRIM",
  "limit_price": 500.0,
  "trade_success": true,
  "trade_message": ""
}
```

- `sell_fraction`은 **그 종목을 지금 보유한 주식 수** 중 파는 비율입니다(매수 금액이나 수익의 비율이 아님).
  따라 팔려면 `매도 수량 = 본인 보유 주식 수 × sell_fraction`을 소수점 아래 버림으로 계산하고, 1주 미만이면
  팔지 않습니다.
- `signal_id`는 일부 매도마다 고유합니다. 재시작·재전달로 같은 TRIM을 두 번 팔지 않도록 처리 여부를 기록하십시오.
- `sell_fraction`이 없거나 0~1 밖이면 주문하지 마십시오. TRIM은 전량 매도를 뜻하지 않습니다.
- `add_signal_id`가 있는 TRIM(`reason`이 `LATE_ADD_STOP`)은 그 `signal_id`의 ADD(`above_slot`)로 산 몫만 다시
  파는 것입니다. **그 ADD를 따라 사지 않았다면 이 TRIM도 따르지 마십시오.** 사지 않은 몫을 팔게 됩니다. 예제
  구독자는 ADD 처리 기록에서 그 ADD를 실제로 주문했을 때만 매도합니다.
- 예제 구독자의 규칙: `signal_id`당 한 번(주문 전에 `runtime/subscriber_add_signals.jsonl`에 기록), 정규장에서만
  매도하며, 장외에 받은 TRIM은 예약하지 않고 건너뜁니다.

### 매도 시그널 (SELL)

```json
{
  "type": "SELL",
  "ticker": "005930",
  "company_name": "삼성전자",
  "price": 90000,
  "timestamp": "2025-01-20T14:20:00",
  "buy_price": 82000,
  "profit_rate": 9.76,
  "sell_reason": "목표가 달성",
  "source": "AI분석",
  "trade_success": true,
  "trade_message": "매도 완료"
}
```

### 이벤트 시그널 (EVENT)

```json
{
  "type": "EVENT",
  "ticker": "005930",
  "company_name": "삼성전자",
  "price": 82000,
  "timestamp": "2025-01-15T12:00:00",
  "event_type": "YOUTUBE",
  "event_description": "신규 영상 업로드",
  "source": "유튜버_홍길동"
}
```

## 💡 활용 예시

### 1. 커스텀 알림 시스템

```python
def callback(message):
    signal = json.loads(message.data.decode("utf-8"))
    
    if signal["type"] == "BUY" and signal["buy_score"] >= 8:
        # Slack, Discord, Email 등으로 알림
        send_notification(f"강력 매수: {signal['company_name']}")
    
    message.ack()
```

### 2. 자동매매 봇

```python
def callback(message):
    signal = json.loads(message.data.decode("utf-8"))
    
    if signal["type"] == "BUY":
        # 본인의 증권 API로 매수
        my_broker_api.buy(
            ticker=signal["ticker"],
            price=signal["price"]
        )
    
    message.ack()
```

### 3. 데이터 수집 및 분석

```python
def callback(message):
    signal = json.loads(message.data.decode("utf-8"))
    
    # 데이터베이스에 저장
    save_to_database(signal)
    
    # 백테스팅 데이터로 활용
    analyze_signal_performance(signal)
    
    message.ack()
```

### 4. 필터링 및 재가공

```python
def callback(message):
    signal = json.loads(message.data.decode("utf-8"))
    
    # 특정 섹터만 필터링
    if signal.get("sector") == "반도체":
        # 자체 Pub/Sub Topic으로 재발행
        my_publisher.publish(MY_TOPIC, json.dumps(signal))
    
    message.ack()
```

## 🔧 고급 설정

### 메시지 필터링 (서버 측)

특정 조건의 메시지만 받기:

```bash
gcloud pubsub subscriptions create my-filtered-signals \
  --topic=projects/PRISM_PROJECT_ID/topics/prism-trading-signals \
  --filter='attributes.signal_type="BUY"'
```

### 재시도 정책 설정

```bash
gcloud pubsub subscriptions update my-prism-signals \
  --min-retry-delay=10s \
  --max-retry-delay=600s
```

### Dead Letter Queue 설정

처리 실패한 메시지 별도 관리:

```bash
# Dead letter topic 생성
gcloud pubsub topics create my-prism-dlq

# 구독에 DLQ 설정
gcloud pubsub subscriptions update my-prism-signals \
  --dead-letter-topic=my-prism-dlq \
  --max-delivery-attempts=5
```

## 🛠️ 문제 해결

### 메시지가 수신되지 않음

1. **구독 확인**:
```bash
gcloud pubsub subscriptions describe my-prism-signals
```

2. **권한 확인**:
```bash
gcloud pubsub subscriptions get-iam-policy my-prism-signals
```

3. **Topic 주소 확인**: `projects/PRISM_PROJECT_ID/topics/prism-trading-signals`가 정확한지 확인

### 인증 오류

```bash
# 서비스 계정 키 경로 확인
export GOOGLE_APPLICATION_CREDENTIALS=/path/to/key.json

# 또는 .env 파일에서
GCP_CREDENTIALS_PATH=/path/to/key.json
```

### 비용 초과 우려

1. **할당량 설정**: GCP Console → Pub/Sub → 할당량에서 제한 설정
2. **구독 일시 중지**:
```bash
gcloud pubsub subscriptions update my-prism-signals \
  --no-enable-message-ordering
```

## 📞 지원 및 문의

- **GitHub Issues**: https://github.com/your-repo/prism-insight/issues
- **Telegram 채널**: @your_channel
- **문서**: https://github.com/your-repo/prism-insight/docs

## ⚠️ 면책 조항

- 본 시그널은 AI 기반 분석 결과이며 투자 권유가 아닙니다.
- 모든 투자 결정과 손실에 대한 책임은 전적으로 투자자 본인에게 있습니다.
- 실제 매매 전 충분한 검토와 테스트를 권장합니다.
- PRISM-INSIGHT는 시그널 정확성을 보장하지 않습니다.

## 🔄 업데이트 내역

- 2025-01-15: 초기 버전 공개
- Topic 공개: projects/PRISM_PROJECT_ID/topics/prism-trading-signals

---

**Happy Trading! 📈**
