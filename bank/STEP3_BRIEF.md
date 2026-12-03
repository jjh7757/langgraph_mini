# 3단계 작업 지시서 — 허브 연결(다른 은행 이체 · 수취 조회 · "처리 중" 결과)

설계서: https://claude.ai/artifact/6vV1ZD4g4MbAUSBMM7Sodn — 이 단계 몫은 D2(결과 셋) · D3(수취 조회 + 이름까지 묶은 승인) · D1(transfer_id 까지 키 한 줄)
앞 단계: `bank/STEP1_BRIEF.md`, `bank/STEP2_BRIEF.md`, `bank/README.md`, `평가/2단계_통합전후_비교_1203.md`

**끝 조건**: 설계서 "사용 장면" 3번 · 4번이 끝까지 돈다 — 실제 로컬 허브 + SimBank(902)와 함께.
- 3번: "영희한테 902은행 <계좌>로 5만 원 보내 줘" → 수취 조회로 받는 사람 이름을 받아 승인 카드에 보여 줌 → 승인 → 은행 A 가 허브로 보냄 → 완료 안내.
- 4번: 받는 은행이 늦게 답하는 계좌(SimBank 끝자리 시나리오) → 은행은 PENDING, 에이전트는 **"처리 중"이라고만** 안내(완료라고 말하지 않음) → 허브가 다시 확인해 결과가 나오면 대화에 **후속 메시지**가 붙음.

## 0. 규격 — 반드시 먼저 읽을 것

- `C:\Users\jjh7757\dev\clearing-hub\docs\SPEC.md` 전부(특히 "빠른 시작", 2절 서명, 3.2 수취 조회, 3.3 이체, 3.4 결과 조회, 3.5 셀프 등록, 4절 허브 → 은행, 5절 오류, **6절 보내는 은행의 처리 순서**, 7절 끝자리 시나리오, 10.2 예치금 · 순채무한도).
- 참고 구현: `clearing-hub/src/bank_sim/`(받는 쪽 · 서명), `clearing-hub/examples/node-bank/`, `clearing-hub/src/clearing_hub/devserver.py`(로컬 허브 + 902 를 한 명령으로).
- clearing-hub 저장소는 **읽기 · 실행만**, 수정 금지. 실행은 그 폴더의 uv 환경으로(`uv run python -m clearing_hub.devserver --hub-port … --sim-port …`). 떠 있는 동안 생기는 `.env.dev` · `dev_hub.db` 는 clearing-hub 폴더가 아니라 **임시 작업 폴더에서** 띄워 생기게 하라(현재 폴더 기준으로 만든다고 README 에 있음).
- **운영 허브(`clearing-hub.ai-agent-develop.cloud`)와 운영 SimBank 에는 절대 요청하지 말 것.** 로컬 devserver 만.

## 1. 은행 A(bank/) — 보내는 쪽

- 계좌에 **계좌번호** 칸을 더한다(허브 · 다른 은행이 쓰는 식별자, 예 `901-0001-01` 꼴, UNIQUE). 시드 계좌에도 채운다. 기존 `account_id` 는 그대로.
- **타행 송금 중간 계정**(은행 내부 계정, 사용자에게 안 보임)을 둔다.
- 새 API(사용자 JWT, 상태 변경은 Idempotency-Key 필수 — 1단계 규칙 그대로):
  - `POST /v1/interbank/inquiry {to_bank, to_account}` → 허브 3.2 → `{holder_name}`. 자기 은행 코드면 400 `SAME_BANK`.
  - `POST /v1/interbank/transfers {from_account_id, to_bank, to_account, amount, expected_holder_name, memo?}`
  - `GET /v1/interbank/transfers/{transfer_id}` (본인 것만)
- 보내기 순서는 **SPEC 6절 그대로**:
  1. (트랜잭션 밖) 허브 수취 조회로 예금주를 다시 확인 → `expected_holder_name` 과 다르면 409 `HOLDER_CHANGED`(돈 안 움직임). 승인 카드에 보인 이름과 실제 받는 사람이 같을 때만 보낸다(D3).
  2. **[한 트랜잭션]** 행 잠금 → 잔액 · 한도 검사 → 사용자 계좌 출금, 중간 계정 입금, `interbank_transfers` 행(status `SENDING`, `transfer_id` = 새 소문자 UUID v4) 저장, 멱등 키 행 저장 → 커밋. 이 트랜잭션은 허브 호출을 감싸지 않는다(허브는 5초까지 걸릴 수 있음).
  3. 허브 `POST /v1/transfers`(서명). 응답 처리:
     - 200 `COMPLETED` → [트랜잭션] 중간 계정 차감, `COMPLETED`, 예금주 저장
     - 4xx + 본문 `status: "FAILED"` → [트랜잭션] 중간 계정 → 사용자 계좌 되돌림, `FAILED` + 사유
     - 202 `PENDING`, `status` 없는 4xx, 5xx, 타임아웃, 통신 오류 → **되돌리지 않음**, `PENDING`
  4. 응답: 그 이체의 **현재 상태**(`COMPLETED` · `FAILED`(사유, 되돌림 완료) · `PENDING`) + transfer_id + 금액 · 받는 사람.
- **멱등과 재시도**: 같은 Idempotency-Key 로 다시 오면 저장된 응답을 그냥 재생하지 말고 **같은 transfer_id 의 지금 상태**를 돌려준다. 그 이체가 아직 `SENDING`(허브에 보냈는지 모르는 채 끊김)이면 **같은 transfer_id 로** 허브에 다시 보낸 뒤 결과를 돌려준다. 새 transfer_id 를 만드는 경우는 "새 키"뿐이다.
- **확인 작업(워커)**: `PENDING` · `SENDING` 이체를 주기적으로 허브 3.4 로 조회해 마무리(SPEC 6절 4-1, 404 규칙 포함). 간격은 설정값(기본 30초, 시험 · 시연은 1~3초). 서버 시작 시 남은 것부터 이어서(6절 5). 앱 lifespan 에서 돌리고, 시험에서 끄고 켤 수 있게.
- 1단계 시험 · 동시성 규칙(행 잠금 순서, 한 트랜잭션)은 그대로 지킨다. 같은 계좌에서 같은 은행 이체 · 다른 은행 이체가 섞여 동시에 와도 잔액이 음수가 되지 않아야 한다.

## 2. 은행 A — 받는 쪽(SPEC 4절, 참가 은행이면 필수)

- `POST {base_url}/inquiry`, `POST {base_url}/receive`, `GET {base_url}/receive/{transfer_id}` — 허브 서명 검증, 응답 서명, `transfer_id` UNIQUE 로 입금 멱등, 입금과 기록을 한 트랜잭션. `base_url` = `/interbank` 접두.
- 키: 은행 Ed25519 개인키는 설정(`BANK_SIGNING_KEY`), 허브 공개키는 설정(`BANK_HUB_PUBLIC_KEY`), 허브 주소 · API 키 · 은행 코드 901 도 설정. 시험용 키는 시험이 만들어 쓴다. 키를 저장소에 커밋하지 말 것.
- 셀프 등록 스크립트 `uv run python -m bank_server.hub_register --invite <코드> --base-url …` (SPEC 3.5), 결과로 받은 값을 어디에 넣는지 README 에.

## 3. 에이전트(src/langgraph_mini/)

- 새 도구 둘(이 단계에서는 도구 추가가 허용된다. 기존 22개의 이름 · 인자 · 설명은 그대로):
  - `inquire_recipient(to_bank, to_account)` — 조회형, 승인 없음, 받는 사람 이름.
  - `transfer_to_other_bank(from_id, to_bank, to_account, amount, holder_name)` — 실행형. **승인 카드(interrupt 요약)에 은행 · 계좌 · 받는 사람 이름 · 금액**이 보인다. `holder_name` 은 params 에 들어가 승인 해시(D3)에 묶인다. 실행은 bankapi 가 은행 `POST /v1/interbank/transfers`(`expected_holder_name`=holder_name, Idempotency-Key = request_id).
  - 메모리 · JSON · SQL 백엔드에서는 이 둘이 "지원 안 함" 구조화 실패를 돌려준다(은행 백엔드 전용).
- **결과 셋(D2)**: `ActionResult` 가 성공 · 실패 말고 **처리 중**을 표현하게 한다(예: `status: SUCCEEDED|FAILED|PENDING`, 기존 `success` 는 하위 호환 유지 — PENDING 이면 `success=False` 가 아니라 별도 상태로 구분되게. 기존 시험 기대값은 바꾸지 말 것). LLM 에게 가는 도구 결과에 "처리 중 — 완료 아님, 확정되면 알림" 이 분명히 드러나야 한다.
- **시스템 프롬프트**: 다른 은행 이체 규칙 몇 줄만 더한다(받는 사람 이름 조회 후 실행 도구 호출, 처리 중이면 완료라고 말하지 말 것, 이름이 사용자가 말한 사람과 다르면 실행 전에 알릴 것). 기존 문장은 고치지 말 것.
- **후속 메시지**: 처리 중으로 끝난 이체를 thread 별로 기억(승인 대기 저장소처럼 JSON · Redis · SQL 중 지금 쓰는 쪽)해 두고, 은행에서 상태가 확정되면 그 대화에 후속 메시지("앞서 처리 중이던 ○○님께 5만 원 이체가 완료/실패…")를 **그래프 상태(메시지 기록)에도** 붙인다. 확인 시점:
  - CLI: 입력을 받기 전마다 확인해 출력.
  - 웹: `GET /api/threads/{thread_id}/followups`(또는 기존 API 짜임에 맞는 이름) + 프런트가 몇 초마다 가볍게 조회해 채팅에 붙임.
  - 같은 후속 메시지는 한 번만.

## 4. 시험

- 픽스처가 **로컬 허브 devserver(허브 + SimBank 902)** 와 **은행 A uvicorn** 을 빈 포트로 띄운다(임시 폴더, SQLite 허브 DB, 허브 재확인 간격 · SimBank 지연은 짧게 — 설정 이름은 clearing-hub 코드에서 찾을 것). 은행 A 를 허브에 셀프 등록하고 예치금을 넣는다(devserver 가 출력 · 저장하는 관리자 토큰으로). 끝나면 모든 프로세스를 끈다. `BANK_HUB_TEST=1` 일 때만 돌고, 없으면 건너뛴다.
- 결정적(LLM 없음 — Orchestration · 은행 API 를 직접, 또는 정해진 tool call 을 내는 가짜 LLM 으로 그래프 전체):
  - 장면 3: 수취 조회 이름 → 승인 카드에 이름 · 금액 → 승인 → COMPLETED, 은행 A 잔액 −, SimBank 쪽 입금 1번.
  - 장면 4: 지연 계좌 → PENDING 응답, 에이전트 결과가 처리 중 → 워커 · 허브 재확인 뒤 COMPLETED → 후속 메시지 1번(두 번 확인해도 1번), 그래프 메시지 기록에도 있음.
  - 받는 계좌 없음(끝자리 시나리오) → FAILED, 출금 되돌림, 사유 안내.
  - 허브가 일시 장애(5xx) → 되돌리지 않고 같은 transfer_id 로 재전송 → 입금 1번.
  - 은행 A 가 출금 커밋 직후, 허브 호출 전에 죽음(흉내) → 재시작 워커가 같은 transfer_id 로 보내 마무리, 입금 1번.
  - 같은 Idempotency-Key 로 두 번 → transfer_id 하나, 입금 1번.
  - 승인 뒤 이름이 바뀜(`expected_holder_name` 불일치) → 409, 돈 안 움직임.
  - 902 → 901 입금(SimBank 가 은행 A 로 보냄, devserver 의 보내기 수단 · SPEC 셀프 시험 3.7 등) → 은행 A 계좌 입금 1번, 같은 transfer_id 재전송에도 1번.
  - 돈의 합: 은행 A(사용자 계좌 + 중간 계정)와 허브 기록이 맞는다.
- 기존 시험은 그대로 통과: 루트 기본 · `BANK_TEST_SERVER=1`, `bank/` 전부. 기존 기대값 변경 금지(꼭 필요하면 이유를 보고에).

## 하지 말 것

- 원격 push, 커밋 뒤 이력 다시 쓰기. clearing-hub · avengers-bank · mahjong_* 수정.
- 운영 허브 · 운영 SimBank · 5432 포트 PostgreSQL 접속.
- LLM(Gemini · Claude) API 호출(평가는 내가 따로 돌린다).
- 허브를 LLM 도구로 직접 노출(SPEC 6절 "하지 말아야 할 것").
- 정산 · 대사(SPEC 10절)는 이번 범위 밖 — 순채무한도에 걸리지 않을 만큼 예치금만 넣는다.

## 끝낼 때

- `bank/README.md`: "허브에 연결하기" 절(로컬 devserver 띄우기 → 셀프 등록 → 설정 → 장면 3 · 4 직접 해 보는 CLI 순서), 상태 표(SENDING · PENDING · COMPLETED · FAILED 와 넘어가는 조건).
- 논리 단위 커밋(한국어, 제목 · 빈 줄 · 본문, 끝에 빈 줄 + `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`).
- 보고: 커밋 목록, 새 · 바뀐 파일, 시험 수 · 결과(각 묶음), 장면 3 · 4 를 직접 재현하는 명령(내가 Gemini 로 돌려 볼 것), 규격과 다르게 한 부분과 이유, 시스템 프롬프트에 더한 문장 그대로, 남은 일.
