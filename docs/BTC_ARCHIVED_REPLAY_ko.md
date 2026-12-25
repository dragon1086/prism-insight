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

`analysis.scenario_replay`의 명령과 Python API는 기본으로 `operational-demo-v1`을 사용합니다.
설정은 `deployment.json` 하나로 전달합니다. `current-live-v2`를 포함한 다른 프로필과
`tools/btc_calculated_economic_study.py`는 과거 실험 재현용입니다.
과거 기록에는 해당 버전의 코드와 프로필을 명시합니다.

기본 프로필은 운영 판단과 같은 런타임·브로커
설정 빌더와 주문·보호·정산 코드를 사용합니다. 주문·포지션·잔고 조회는 로컬 모의
거래소가 처리합니다.

1. 새 비교마다 운영 체크아웃 루트에서 판단 배치와 동일한 계정·환경·Python으로
   `sh tools/btc_capture_replay_deployment.sh`을 실행합니다.
   출력을 접근이 제한된 연구 디렉터리의 `deployment.json`에 저장합니다.
   이 파일은 커밋, 예약표 지문, 실행 코드 지문과 허용된 설정만 담습니다. 저장소에 올리지 않습니다.
   재생은 관측 시점의 코드와 로컬 실행 모듈을 비교합니다. 이후 서버 변경은 새로 관측해야 확인됩니다.
   꺼진 설정은 `null`로 기록합니다. Python에서는 읽어 온 객체를 `deployment=`로 넘깁니다.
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
  --deployment deployment.json
```

첫 목표 전 보호에는 재생 시점까지 완성된 30분 Mark 봉을 사용합니다. 봉 안의 실제
체결 순서와 주문장 대기열은 알 수 없으므로 OHLC·OLHC 가정을 분리합니다. 초기 계좌는
재생 계약의 별도 입력으로 두며 운영 계좌의 미결 상태를 자동으로 복원하지 않습니다.
합성 모델 자료의 검사는 기능 검증으로 기록하고, 운영 수익성 승격은 별도 근거가 필요합니다.


수익성 검증의 `baseline_contract`에는 기준 재생 보고서의 `contract`를 그대로 제공합니다.
기본 비용의 전체 일정과 소스·요청 계약이 일치해야 합니다. 모의 응답이나 일부 시점만 추린 실험은
탐색에만 사용합니다. 별도 스크립트가 산출한 수익률을 운영 재생 성과로 대체하지 않습니다.
