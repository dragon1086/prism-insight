# BTC 과거 복기 백업 복원

7일이 지나 운영 DB에서 정리된 복기 원문이 필요하면 검증된 별도 보관본을 복원한다.
백업 당시 DB 전체와 관련 Git 기록을 사용하므로 원문을 재구성하거나 누락값을 채우지 않는다.

db 서버의 백업 디렉터리에 있는 `offsite_ack.json`에서 `archive` 값을 확인한 뒤 실행한다.

2026-12-12부터 정기 백업은 db 서버 블록 스토리지에만 남고 백엔드로 보내지 않는다(사용자 결정). 백엔드에 남은 보관본은 2026-11-24 것이 마지막이며, 그 뒤의 복기 원문은 운영 DB나 db 서버 백업에서 찾는다.

```bash
cd /root/prism-insight
PYTHONPATH=prism-btc:. python3 tools/restore_btc_replay_archive.py archive-여기에_영수증_ID
```

성공 시 별도 서버의 `/root/prism-btc-replays/restore-.../` 경로를 반환한다. 그 안의
`snapshot.sqlite`는 해시와 SQLite 무결성을 검증한 복원본이며, `history.git`에는 복기 기록에
참조된 코드가 포함된다. `restore-proof.json`의 `source_head`와 `raw_sha256`으로 출처를 확인한다.
기존 운영 DB와 보관본은 변경하지 않는다. 이 복원에는 DB 크기 이상의 임시 여유 공간이 필요하고,
기존 복원 디렉터리가 있으면 추가 복원을 중단한다. 삭제는 자동으로 하지 않는다.

복기 테이프와 코드 복원은 시장 데이터·실제 체결 재현·수익성 입증을 대신하지 않는다.

## 운영 데모와 같은 정책으로 재생

현재 데모의 계산 검토·진입 계약·수수료 참조·준비 주문안을 함께 검사할 때
`operational-demo-v1` 프로필을 사용합니다. 이 프로필은 운영 판단과 같은 런타임·브로커
설정 빌더와 주문·보호·정산 코드를 사용합니다. 주문·포지션·잔고 조회는 로컬 모의
거래소가 처리합니다.

1. 비교 전에 운영 버전과 해당 버전의 판단 예약 옵션을 확인합니다. 운영 환경에서
   `live.scenario_demo_policy.SETTING_KEYS`에 등록된 값만 읽기 전용 JSON으로 내보냅니다.
   꺼진 값은 `null`을 기록합니다. 누락과 비허용 항목은 재생이 거절합니다.
2. 실제 DRAFT/SELECT를 새로 실행할 때는 명시적으로 등록하고, 기존 `GuardedModelCall`과
   호출 전 보호 콜백을 런타임에 전달합니다. 동일한 계약의 다른 프로세스에서는 아래처럼
   저장한 원 요청·응답과 경제 시계를 재생합니다.
3. 비교군의 가격 원본, 모델 정책, 초기 상태, 비용, 지연, 실행 시간표를 고정합니다.
   용도가 다른 모델 응답은 새 판단으로 취급합니다. 모델이 바뀐 영향과 동일 의도에서 코드가
   주문·보호·정산을 바꾼 영향은 별도 비교합니다.

```bash
PYTHONPATH=prism-btc:. python -m analysis.scenario_replay \
  --input market.json.gz --output /tmp/btc-twin-recheck \
  --tape recorded-tape.jsonl.gz --mode frozen \
  --policy-profile operational-demo-v1 --demo-settings demo-settings.json
```

첫 목표 전 보호에는 재생 시점까지 완성된 30분 Mark 봉을 사용합니다. 봉 안의 실제
체결 순서와 주문장 대기열은 알 수 없으므로 OHLC·OLHC 가정을 분리합니다. 초기 계좌는
재생 계약의 별도 입력으로 두며 운영 계좌의 미결 상태를 자동으로 복원하지 않습니다.
합성 모델 자료의 검사는 기능 검증으로 기록하고, 운영 수익성 승격은 별도 근거가 필요합니다.
