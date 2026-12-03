# 2단계 작업 지시서 — 에이전트를 은행 서버에 연결

설계서: https://claude.ai/artifact/6vV1ZD4g4MbAUSBMM7Sodn (핵심 설계 결정 D1 · D3 · D4 가 이 단계 몫)
1단계 결과: `bank/` (은행 A 서버, `bank/README.md` 에 API 표 · 에이전트 도구 대응표 · 원본과 다른 점)

**목표**: langgraph_mini 에이전트가 자기 안의 도메인 코드 대신 은행 서버 HTTP API 로 조회 · 실행하게 한다. 대화 · 승인 · 복구 흐름과 도구 22개의 모양(이름 · 인자 · LLM 이 보는 결과와 오류 이름)은 그대로 둔다.

**끝 조건**: 결정적 시험(LLM 없음)이 은행 백엔드로 통과하고, golden set 24개를 "통합 전(메모리)"과 "통합 후(은행)"로 나란히 돌릴 준비가 끝남. golden set 실제 실행은 Gemini 키가 필요해서 이번 작업에서 하지 않는다(아래 6절).

## 1. 연결 지점: 저장소가 아니라 서비스를 바꿔 끼운다

- `agent/assembly.py` 의 `Services`(account_query · account_transfer · account_manage · card_query · card_status · card_reissue · billing_query · billing_payment)는 Protocol 로 정의돼 있다. 각 Protocol 을 **은행 API 를 부르는 구현체**로 새로 만든다(새 패키지 `src/langgraph_mini/bankapi/`).
  - 저장소(find_by_id/save) 단위로 바꾸지 말 것: 이체 · 납부 같은 "읽고-바꾸고-저장"을 에이전트 쪽에서 하면 은행의 한 트랜잭션 · 잠금 · 한도 검사를 건너뛴다.
- 은행 오류 코드를 **기존 도메인 예외로 되돌려** 던진다(예: `INSUFFICIENT_BALANCE` → `InsufficientBalanceError`, 404 계좌 → `AccountNotFoundError`, 카드 상태 전이 위반 → 기존 카드 예외, `BILL_ALREADY_PAID` → `BillAlreadyPaidError`, 403 → `NotOwnerError`). 그래야 `OrchestrationService.approve()` 의 구조화와 LLM 이 보는 `error_type` 이 통합 전과 같다. 대응 못 하는 코드는 새 예외 하나(`BankApiError(code, message)`)로.
- 반환값도 기존 도메인 객체(Account · Transaction · Card · Bill · ReissueRequest 등)로 만들어 돌려준다. 영문 API 값 ↔ 한국어 도메인 값 변환은 한 파일(`bankapi/mapping.py`)에 모은다(대응표는 `bank/README.md`).
- 소유권 사전 검사(`orchestration/ownership.py` 가 쓰는 `Repos`)는 은행 조회 API 를 쓰는 **읽기 전용 저장소 어댑터**로 채운다. 은행이 403 을 주면 `NotOwnerError`, 404 면 해당 NotFound. 최종 판단은 은행이 한다(D4) — 에이전트 쪽 검사는 사용자에게 승인 카드를 띄우기 전 빠른 거절일 뿐.

## 2. 사용자 토큰 (D4)

- 은행은 사용자 JWT 로만 부른다. 관리자 키 · 공용 서비스 키를 만들지 말 것.
- `Services` 는 프로세스에 하나라 호출마다 requester 를 모른다 → **현재 요청의 은행 토큰을 contextvar 로** 둔다(기존 `db/postgres.py` 의 `current_connection()` 과 같은 방식). 도구 함수 · 복구 노드가 `AgentContext` 를 꺼낼 때 그 requester 의 토큰을 contextvar 에 걸고, bankapi 구현체는 그 값만 쓴다. 토큰이 없으면 바로 오류(조용히 다른 사람으로 부르지 않음).
- 토큰을 얻는 곳: `BankSessionProvider`(requester_id → JWT). 데모 · 시험 · 평가에서는 시드 사용자 로그인(`bank/README.md` 의 시험용 비밀번호, `bank/src/bank_server/seed.py`)으로 받고 만료 전 다시 받는다. 웹(`api/app.py`)은 지금처럼 데모 사용자 고정이면 같은 방식으로 충분하다 — 실제 사용자 로그인 화면은 이번 범위 밖.

## 3. 멱등 키 한 줄 (D1)

- 실행형 호출의 `Idempotency-Key` = Orchestration 의 `request_id`(= tool_call_id) 그대로. 한 요청이 여러 은행 호출로 나뉘면(있다면) `"{request_id}:{순번}"` 처럼 결정적으로 만든다. 무작위 키 금지.
- 네트워크 오류 · 타임아웃 · 5xx 면 **같은 키로** 최대 3번 다시 보낸다(짧은 대기). 다시 보내도 안전한 이유가 멱등 키다. 4xx 는 다시 보내지 않는다.
- 은행이 409 `IDEMPOTENCY_KEY_REUSED` 를 주면 새 예외 `IdempotencyConflictError` 로.
- 조회(GET)는 키 없이.

## 4. 승인 내용 해시 (D3 의 이번 단계 몫)

- `PendingRequest` 에 `params_hash`(action + 정규화한 params 의 SHA-256)를 저장한다(propose · revise 때 갱신). JSON · Redis · SQL 저장소 모두에서 저장 · 복원되게.
- `approve()` 는 실행 직전 해시를 다시 계산해 다르면 실행하지 않고 `ApprovalMismatchError` 로 구조화된 실패를 돌려준다.
- `propose()` 에 **같은 request_id 인데 다른 params** 가 오면(지금은 기존 대기 요청을 그냥 돌려줌) 조용히 넘기지 말고 `IdempotencyConflictError`. 같은 params 면 지금처럼 기존 것을 돌려준다.
- 수취인 이름 조회(허브 `/v1/inquiry`)는 3단계 몫이라 지금은 하지 않는다.

## 5. 조립과 설정

- `agent/wiring.py` 에 `build_orchestration_bank(base_url, session_provider)` 를 더하고, CLI · 웹은 환경 변수 `LANGGRAPH_MINI_BACKEND=bank` + `BANK_BASE_URL` 일 때 이것을 쓴다. 기본값과 기존 JSON · SQL 경로는 그대로 동작해야 한다.
- Pending/Completed 저장소(승인 대기 · 끝난 요청)는 지금처럼 에이전트 쪽에 둔다.
- HTTP 클라이언트는 httpx(동기 — 에이전트 코드가 동기다). 타임아웃을 명시한다.
- 조건부 이체: 계산은 은행 잔액 조회로, 실행은 `POST /transfers` + `expected_from_balance = quote.balance_snapshot`. 409 `BALANCE_CHANGED` → 기존 `StaleConditionalTransferError`.

## 6. 평가 하네스 (golden set 을 두 백엔드로)

- `evals/harness.py` 의 시드 S0~S6(`_seed_s0` …)과 `snapshot()` 을 은행 백엔드에서도 재현한다. 사례마다 은행 DB 를 초기 상태로 되돌리고 시드를 적용해야 한다.
- 방법: 은행 서버에 **시험 전용 엔드포인트**를 더한다 — `BANK_ENABLE_TEST_ENDPOINTS=1` 일 때만 라우터를 붙인다(기본 꺼짐, 운영에서 절대 안 켜짐을 README 에 명시). `POST /v1/_test/reset {"scenario": "S0".."S6"}` 와 `GET /v1/_test/snapshot` (harness.snapshot 과 같은 모양 — 상태 값은 한국어 도메인 값으로 바꿔 비교되게, 또는 harness 쪽에서 변환). 시나리오 데이터는 은행 쪽 `seed.py` 를 재사용.
- `run_eval.py` 에 `--backend memory|bank`(기본 memory)를 더한다. bank 면 `BANK_BASE_URL` 로 붙고, 사례마다 reset → 실행 → snapshot.
- 이번 작업에서는 **LLM 을 부르는 평가를 실행하지 않는다**(키 없음). 대신 LLM 을 가짜(정해진 tool call 을 내는 스텁)로 바꾼 하네스 자체 시험이 이미 있으면(`tests/test_evals_harness.py`) 그것을 bank 백엔드로도 돌려 하네스 배선이 맞는지 확인한다.

## 7. 시험

- 은행 서버를 **실제로 띄운 상태**에서 돈다: pytest 픽스처가 `bank/` 의 uvicorn 을 하위 프로세스로 띄운다(포트는 비어 있는 것으로, DB 는 `postgresql+asyncpg://postgres@127.0.0.1:55432/bank_agent_test` — 없으면 만듦, alembic upgrade, 시험 엔드포인트 켬). `BANK_TEST_SERVER` 같은 환경 변수가 없으면 이 시험들은 건너뛰어 기존 CI 를 깨지 않는다.
- 꼭 있어야 할 결정적 시험(bank 백엔드, LLM 없음 — Orchestration 을 직접 부름, 기존 README 의 S1~S7 · F1~F7 과 같은 장면):
  - 조회 · 이체 · 카드 정지 · 납부 · 거절 · 승인 전 수정 → 결과와 은행 잔액 · 상태가 통합 전과 같다.
  - F1~F7 이 같은 `error_type` 으로 나온다.
  - **같은 request_id 로 approve 를 두 번**(재실행 흉내) → 은행 출금 1번.
  - **은행 응답이 끊김**(httpx 전송층에서 첫 응답을 버리는 가짜 transport 등) → 같은 키로 재전송, 출금 1번, 결과 성공.
  - 승인 뒤 params 를 바꿔 approve → `ApprovalMismatchError`, 은행 상태 그대로.
  - 같은 request_id 다른 params 로 propose → `IdempotencyConflictError`.
  - 토큰 없이 서비스 호출 → 오류(은행을 부르지 않음). 다른 사용자 토큰으로 남의 계좌 이체 → `NotOwnerError`, 은행 상태 그대로.
- 기존 시험은 한 줄도 깨지면 안 된다: 루트 `uv run pytest -q` 가 지금처럼 `219 passed, 48 skipped` 이상(새 시험 더해짐). `bank/` 시험(138개)도 그대로 통과.

## 하지 말 것

- 원격 push, 다른 저장소 수정, 5432 포트 PostgreSQL, 비밀번호 추측.
- 도구의 이름 · 인자 · 설명문 변경(LLM 비교가 흐려짐). 시스템 프롬프트 변경.
- LLM(Gemini · Claude 등) API 호출. LangSmith 업로드.
- 허브 연동 · 수취 조회 · "처리 중" 결과(3단계).

## 끝낼 때

- `bank/README.md` 또는 루트 README 에 "은행 백엔드로 실행하기" 절: 은행 띄우기 → 에이전트를 `LANGGRAPH_MINI_BACKEND=bank` 로 → 평가 `--backend bank`.
- 논리 단위 커밋(한국어 메시지, 제목 · 빈 줄 · 본문, 끝에 빈 줄 + `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`). 커밋 뒤 이력 다시 쓰기(filter-branch · rebase) 금지 — 고칠 게 있으면 새 커밋.
- 보고: 커밋 목록, 새 · 바뀐 파일, 시험 수 · 결과(루트 · bank · 새 결정적 시험 각각), 은행 오류 코드 → 도메인 예외 대응표, 통합 전과 결과가 달라질 수 있는 부분(있다면 golden set 의 어느 사례에 영향이 갈지), golden set 실행 명령 두 줄(memory · bank), 남은 일.
