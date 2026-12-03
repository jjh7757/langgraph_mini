# 은행 A 서버 (코드 901)

langgraph_mini 에이전트가 2단계부터 자기 도메인 코드 대신 부르게 될 **은행 HTTP API**.
FastAPI + SQLAlchemy 2(async, asyncpg) + PostgreSQL + Alembic, Python 3.13. 이 폴더는 독립 uv 프로젝트다.

> 계층 구조와 응답 규칙은 본인이 먼저 만든 뼈대 AvengersBank(https://github.com/jjh7757/avengers-bank, main 의 11-04 설계)를 따름 — 그 설계 문서는 `docs/initial-design-avengers-bank/`.
> 도메인 규칙(계좌 · 카드 · 청구서)은 langgraph_mini `src/langgraph_mini/{account,card,billing}` 을 옮겼다.

## 실행

```bash
cd bank
uv sync

# 설정: .env.example 을 .env 로 복사해 고친다(접두어 BANK_)
#   BANK_DATABASE_URL=postgresql+asyncpg://postgres@127.0.0.1:55432/bank
#   BANK_JWT_SECRET_KEY=<32자 이상>
cp .env.example .env

# DB 는 미리 만들어 둔다(예: CREATE DATABASE bank;)
uv run alembic upgrade head          # 테이블 만들기
uv run python -m bank_server.seed    # 데모 데이터(여러 번 돌려도 됨)
uv run uvicorn bank_server.main:app --port 8001   # http://127.0.0.1:8001/docs
```

### 시험

```bash
cd bank
uv run pytest -q                                   # 전부(실제 PostgreSQL 필요)
BANK_CONCURRENCY_REPEAT=50 uv run pytest -q tests/test_concurrency.py   # 동시성 시험 반복 횟수(기본 20)
```

- `TEST_DATABASE_URL`(기본 `postgresql+asyncpg://postgres@127.0.0.1:55432/bank_test`). DB 가 없으면 만들고,
  세션 시작 때 public 스키마를 비운 뒤 `alembic upgrade head` 로 만든다(마이그레이션도 같이 검증).
  붙지 못하면 bank 시험은 전부 건너뛴다.
- langgraph_mini 루트에서 `uv run pytest` 를 돌리면 이 폴더는 모으지 않는다(bank 의존성이 없는 환경이라
  `tests/conftest.py` 가 스스로 빠짐). 루트 시험 결과는 예전과 같다.

### 시드 데이터

langgraph_mini `src/langgraph_mini/agent/demo_data.py` 와 같은 id · 이름 · 잔액. 로그인 아이디 = user_id,
**비밀번호는 모두 시험용 값 `demo-pass-1234`**(`bank_server/seed.py` 의 `SEED_PASSWORD`).

| 사용자(login_id) | 이름 | 계좌 | 별명 | 잔액 | 그 밖 |
|---|---|---|---|---|---|
| demo-user | 데모 사용자 | demo-acc-1 | 생활비 | 500,000 | demo-card-1 생활비 체크카드(체크, 사용가능), demo-bill-1 전기요금 45,000(납기 = 시드 날 + 10일, 미납) |
| | | demo-acc-2 | 저축 | 2,000,000 | |
| demo-user-2 | 김철수 | demo-acc-3 | 김철수 | 300,000 | |
| demo-user-3 | 이영희 | demo-acc-4 | 이영희 | 1,200,000 | |

계좌번호(3단계 — 허브 · 다른 은행이 쓰는 식별자, `accounts.account_number` UNIQUE): demo-acc-1 `901-0001-01`,
demo-acc-2 `901-0001-02`, demo-acc-3 `901-0002-01`, demo-acc-4 `901-0003-01`, (S3 의 demo-acc-5 `901-0001-03`).
그 밖(가입 · 시험이 만든 계좌)은 DB 시퀀스로 `901-9xxxxxxx`. 다른 은행에서 이 은행으로 보낼 때 받는 계좌는 이 번호다.

## API (모두 `/v1` 아래, 🔒 = `Authorization: Bearer <JWT>`, 🔑 = `Idempotency-Key` 헤더 필수)

| 묶음 | 메서드 | 경로 | | 설명 |
|---|---|---|---|---|
| users | POST | `/users/signup` | | 회원가입 → 201 |
| | POST | `/users/login` | | JWT 발급 |
| | GET | `/users/me` | 🔒 | 내 정보 |
| accounts | GET | `/accounts` | 🔒 | 내 계좌 목록 + `total_balance` |
| | GET | `/accounts/{id}` | 🔒 | 계좌 상세(남의 계좌 403) |
| | GET | `/accounts/{id}/transactions` | 🔒 | 거래 내역, 최근 순. 선택 필터 `start_date` `end_date`(KST 날짜, 포함) `min_amount` `max_amount` `transaction_type` |
| | PATCH | `/accounts/{id}` | 🔒🔑 | 별명 변경 `{nickname}` |
| transfers | POST | `/transfers` | 🔒🔑 | 즉시 이체 `{from_account_id, to_account_id, amount, expected_from_balance?}` → 201 |
| | POST | `/transfers/split` | 🔒🔑 | 분할 이체 `{from_account_id, targets:[{account_id, amount}]}` → 201 |
| cards | GET | `/cards` | 🔒 | 내 카드(내 계좌에 묶인 카드) |
| | GET | `/cards/{id}` | 🔒 | 카드 상세 |
| | POST | `/cards/{id}/lock` | 🔒🔑 | 일시 잠금 |
| | POST | `/cards/{id}/unlock` | 🔒🔑 | 잠금 해제 |
| | POST | `/cards/{id}/report-lost` | 🔒🔑 | 분실 정지 |
| | POST | `/cards/{id}/reissue` | 🔒🔑 | 재발급 신청 `{delivery_address: HOME\|WORK}` → 201 |
| | GET | `/cards/{id}/reissue-requests` | 🔒 | 그 카드의 재발급 신청들 |
| | GET | `/reissue-requests/{id}` | 🔒 | 재발급 신청 한 건 *(도구에 맞춰 더함)* |
| | PATCH | `/reissue-requests/{id}` | 🔒🔑 | 배송지 변경 `{delivery_address}` |
| | POST | `/reissue-requests/{id}/cancel` | 🔒🔑 | 재발급 신청 취소 *(도구에 맞춰 더함)* |
| transfers *(6단계)* | POST | `/transfers/inquiry` | 🔒 | 같은 은행 계좌번호 → 받는 사람 `{to_account}` → `{account_id, account_number, holder_name}`. 번호를 알아야 그 한 계좌만(남의 계좌 목록 · 잔액은 안 줌). 없으면 404 `ACCOUNT_NOT_FOUND`, 형식이 틀리면 422 `INVALID_ACCOUNT_NUMBER` |
| bills | GET | `/bills?status=unpaid` | 🔒 | 청구서(납기 빠른 순). `status` = `unpaid` · `paid` · 생략(전부) |
| | POST | `/bills/{id}/pay` | 🔒🔑 | 단건 납부 `{account_id}` |
| | POST | `/bills/pay-all` | 🔒🔑 | 일괄 납부 `{account_id, bill_ids?}`(생략하면 내 미납 전부) |
| | GET | `/bills/{id}` | 🔒 | 청구서 한 건(없음 404 · 남의 것 403) *(2단계: 에이전트 승인 전 소유권 확인용으로 더함)* |
| interbank *(3단계)* | POST | `/interbank/inquiry` | 🔒 | 다른 은행 받는 사람 이름 `{to_bank, to_account}` → `{holder_name}`(허브 3.2). 자기 은행 코드면 400 `SAME_BANK`, 계좌번호 형식이 틀리면 허브에 묻기 전에 422 `INVALID_ACCOUNT_NUMBER` *(6단계)* |
| | POST | `/interbank/transfers` | 🔒🔑 | 다른 은행으로 보내기 `{from_account_id, to_bank, to_account, amount, expected_holder_name, memo?}` → 지금 상태(200 `COMPLETED` · 200 `FAILED`(되돌림 완료) · 202 `PENDING`) |
| | GET | `/interbank/transfers/{transfer_id}` | 🔒 | 다른 은행 이체 한 건(본인 것만, 남의 것 403) |

허브가 부르는 API(사용자 JWT 아님, 허브 서명 — SPEC 4절): `POST /interbank/inquiry`, `POST /interbank/receive`,
`GET /interbank/receive/{transfer_id}` (`/v1` 밖, base_url = `http://<이 서버>/interbank`). 아래 "허브에 연결하기".

응답 규칙(AvengersBank 와 같음):

- 성공 `{"data": ..., "message": ...}`, 실패 `{"error": {"code": "INSUFFICIENT_BALANCE", "message": "...", "details": []}}`
- 400 처리 불가 · 401 인증 · 403 남의 것 · 404 없음 · 409 충돌(상태 · 멱등 키) · 422 형식(`details` 에 필드별 이유)
- 금액은 원 단위 정수(`strict`): 0 이하 · 음수 · 문자열 · 소수 · true 는 422.
- 받는 계좌는 남의 것이어도 된다(소유권은 출금 계좌만 검사). 이체 응답에는 받는 계좌 잔액을 넣지 않는다.
- 상태 값은 영문 이름(`USABLE`, `HOME`, `TRANSFER_OUT` …)과 한국어 `*_label`(`사용가능`, `집`, `이체출금` …)을 같이 준다.

| 코드 | HTTP | 언제 |
|---|---|---|
| `AUTHENTICATION_REQUIRED` · `INVALID_TOKEN` · `INVALID_CREDENTIALS` | 401 | 토큰 없음 · 잘못됨 · 로그인 실패 |
| `LOGIN_ID_ALREADY_EXISTS` | 409 | 아이디 중복 |
| `ACCOUNT_NOT_FOUND` / `ACCOUNT_FORBIDDEN` | 404 / 403 | 계좌 없음 / 남의 계좌 |
| `DUPLICATE_NICKNAME` | 409 | 같은 사용자의 다른 계좌와 별명이 같음 |
| `SELF_TRANSFER_NOT_ALLOWED` | 400 | 출금 계좌 = 받는 계좌(분할 대상에 섞인 경우 포함) |
| `INSUFFICIENT_BALANCE` | 400 | 잔액 부족(이체 · 납부) |
| `PER_TRANSFER_LIMIT_EXCEEDED` / `DAILY_LIMIT_EXCEEDED` | 400 | 1회 · 1일 한도(계좌 컬럼, 기본 1천만 · 5천만) |
| `BALANCE_CHANGED` | 409 | `expected_from_balance` 와 실행 시점 잔액이 다름 |
| `CARD_NOT_FOUND` / `CARD_FORBIDDEN` | 404 / 403 | |
| `CARD_NOT_USABLE` · `CARD_NOT_LOCKED` · `CARD_ALREADY_LOST` · `CARD_NOT_LOST` | 409 | 상태 전이 위반 |
| `REISSUE_REQUEST_NOT_FOUND` / `REISSUE_REQUEST_FORBIDDEN` | 404 / 403 | |
| `REISSUE_REQUEST_ALREADY_EXISTS` · `REISSUE_REQUEST_NOT_MODIFIABLE` | 409 | 중복 신청 · 접수 상태가 아님 |
| `BILL_NOT_FOUND` / `BILL_FORBIDDEN` / `BILL_ALREADY_PAID` | 404 / 403 / 409 | |
| `IDEMPOTENCY_KEY_REQUIRED` · `IDEMPOTENCY_KEY_INVALID` | 400 | 키 없음 · 255자 초과 |
| `IDEMPOTENCY_KEY_REUSED` | 409 | 같은 키 + 다른 요청 |
| `VALIDATION_ERROR` | 422 | 형식 |
| `SAME_BANK` | 400 | 다른 은행 이체 · 조회인데 받는 은행이 이 은행 |
| `INVALID_ACCOUNT_NUMBER` *(6단계)* | 422 | 계좌번호 형식이 아님(숫자 · 하이픈 · 공백, 숫자 6~20자리) — 수취 조회 · 다른 은행 보내기 · 같은 은행 수취 조회. 허브 · 받는 은행에 묻기 전에 |
| `RECIPIENT_NOT_FOUND` / `BANK_NOT_FOUND` / `RECIPIENT_INACTIVE` | 404 / 404 / 400 | 허브 수취 조회: 받는 계좌 없음 · 없는 은행 코드 · 해지 · 정지 계좌 |
| `HOLDER_CHANGED` | 409 | 보내기 직전 다시 조회한 예금주가 `expected_holder_name`(승인 카드의 이름)과 다름 — 돈 안 움직임 |
| `HUB_UNAVAILABLE` · `RECEIVER_UNAVAILABLE` · `HUB_REJECTED` | 502 | 허브 연결 실패 · 응답 서명 틀림 · 받는 은행 무응답(수취 조회) · 허브가 요청을 거절 |
| `INTERBANK_NOT_CONFIGURED` | 503 | 허브 연결 설정(아래 "허브에 연결하기")이 없음 |
| `INTERBANK_TRANSFER_NOT_FOUND` / `INTERBANK_TRANSFER_FORBIDDEN` | 404 / 403 | 다른 은행 이체 조회 |

| `ADMIN_TOKEN_REQUIRED` / `ADMIN_TOKEN_INVALID` | 401 / 403 | 관리자 API — 토큰 헤더 없음 / 틀림 · 서버에 `BANK_ADMIN_TOKEN` 없음 |
| `TRACE_NOT_FOUND` | 404 | 관리자 추적 — 그 키로 남은 기록 없음 |

### 운영자 추적 API(5단계, 설계서 D5)

| 메서드 | 경로 | 설명 |
|---|---|---|
| GET | `/v1/admin/trace/{idempotency_key}` | 헤더 `X-Admin-Token`(= `BANK_ADMIN_TOKEN`, 사용자 JWT 와 따로). 그 키의 멱등 기록(요청 해시 · 저장된 응답), 응답이 가리키는 같은 은행 이체 행 · 거래 내역, 그 키로 만든 다른 은행 이체 행 · **상태 변화**(`interbank_status_events`) · **허브 호출 원문**(`interbank_hub_exchanges` — 서명된 요청 헤더 · 본문, 응답 상태 · 서명 헤더 · 본문, 서명 검증 결과, `X-Api-Key` 는 앞 4자만), 중간 계정 지금 잔액 |

- 토큰 헤더가 없으면 401, 틀리거나 서버에 `BANK_ADMIN_TOKEN` 이 없으면 403(꺼짐). 읽기만 한다.
- 허브 호출 원문은 다른 은행 이체에 관한 호출(`POST /v1/transfers` · `GET /v1/transfers/{id}`)만 남긴다(SPEC 2.5 권장 ·
  체크리스트). 남긴 본문 · 헤더로 요청 서명(은행 공개키) · 응답 서명(허브 공개키)을 다시 검증할 수 있다
  (`bank/tests/test_admin_trace.py`). 수취 조회는 돈과 무관해 남기지 않는다. 보관 실패는 이체 처리를 막지 않는다(로그만).
- 에이전트 웹의 운영자 화면(`/ops/trace`, 루트 README)이 이 API 와 허브 관리자 API 를 한 화면으로 잇는다.
- 마이그레이션 `0003_trace`(표 두 개).

### 시험 전용 엔드포인트(기본 꺼짐)

`BANK_ENABLE_TEST_ENDPOINTS=1` 일 때만 붙는다(`main.create_app`). **인증 없이 DB 전체를 지우므로 운영에서는 절대
켜지 않는다.** langgraph_mini 의 결정적 시험 · golden set 평가(`--backend bank`)가 사례마다 쓴다.

| 메서드 | 경로 | 설명 |
|---|---|---|
| POST | `/v1/_test/reset` `{"scenario": "S0".."S6"}` | 모든 테이블을 비우고 시드 + 평가 시나리오(`seed.py` 의 `SCENARIOS` — `evals/harness.py` 의 S0~S6 와 같은 상태) |
| GET | `/v1/_test/snapshot?bills_owner_id=demo-user` | `evals/harness.py` 의 `snapshot()` 과 같은 모양(모든 계좌 잔액 · 카드 상태 · 청구서 상태 · 카드별 재발급 신청). 상태는 한국어 도메인 값 |
| POST | `/v1/_test/interbank/worker` `{"enabled": bool}` | 다른 은행 이체 확인 작업 멈춤 · 다시 켬(3단계 — "처리 중"을 붙잡아 둘 때) |
| POST | `/v1/_test/interbank/run-once` | 확인 작업 한 바퀴를 지금 바로 |
| GET | `/v1/_test/interbank/ledger` | 돈의 합 확인용: 사용자 계좌 합 · 중간 계정 · 보낸 이체(상태별) · 받은 입금 |

`BANK_TEST_CRASH_AFTER_DEBIT=1`(시험 엔드포인트가 켜져 있을 때만 들음): 다른 은행 이체에서 출금을 커밋한 직후, 허브를
부르기 전에 프로세스를 끝낸다(장애 흉내 — 재시작한 확인 작업이 같은 transfer_id 로 마무리하는지 보는 시험용). 6단계부터
같은 은행 이체(`POST /transfers`)도 이체 · 멱등 키 행을 커밋한 직후 · 응답 전에 끝낸다(에이전트가 답을 못 받음 → 같은
키로 다시 물어 확정하는지 — 장애 주입 3 의 같은 은행 판).

## 은행 백엔드로 실행하기(2단계 — 에이전트를 이 서버에 연결)

에이전트(langgraph_mini)는 `LANGGRAPH_MINI_BACKEND=bank` + `BANK_BASE_URL` 이면 자기 안의 도메인 코드 대신 이 서버의
HTTP API 로 조회 · 실행한다(`src/langgraph_mini/bankapi/`, 조립은 `agent/wiring.py` 의 `build_orchestration_bank`).
도구 22개의 이름 · 인자 · 결과 모양과 대화 · 승인 · 복구 흐름은 그대로다. 은행은 사용자 JWT 로만 부르며(데모는 시드
사용자 로그인 — 시험용 비밀번호, 다르면 `BANK_SEED_PASSWORD`), 승인 대기 · 끝난 요청 저장소는 에이전트 쪽에 둔다.

```bash
# 1) 은행 띄우기(평가까지 하려면 시험 전용 엔드포인트를 켠다 — 로컬에서만)
cd bank
uv run alembic upgrade head && uv run python -m bank_server.seed
BANK_ENABLE_TEST_ENDPOINTS=1 uv run uvicorn bank_server.main:app --port 8001

# 2) 에이전트를 은행 백엔드로(루트에서) — CLI. 승인 대기 · 끝난 요청은 data/bank/*.json
LANGGRAPH_MINI_BACKEND=bank BANK_BASE_URL=http://127.0.0.1:8001 uv run langgraph-mini
#    웹(api/app.py)도 같은 환경 변수(승인 대기 Redis · 끝난 요청 Postgres 는 지금처럼 DATABASE_URL · REDIS_URL)

# 3) golden set 을 통합 전(메모리) · 통합 후(은행)로 나란히 — GOOGLE_API_KEY 필요
uv run --group eval python -m evals.run_eval --priority all --local
BANK_BASE_URL=http://127.0.0.1:8001 uv run --group eval python -m evals.run_eval --priority all --local --backend bank
#    (--local 을 빼면 같은 LangSmith Dataset 에 Experiment 두 개: langgraph-mini-* / langgraph-mini-bank-*)
#    bank 는 사례마다 /v1/_test/reset → 실행 → /v1/_test/snapshot, 은행 DB 가 하나라 하나씩 돈다

# 4) 은행 백엔드 결정적 시험(LLM 없음) — bank/ 의 uvicorn 을 빈 포트로 띄우고 끝나면 끈다
#    DB: BANK_TEST_DATABASE_URL(기본 postgresql+asyncpg://postgres@127.0.0.1:55432/bank_agent_test, 없으면 만듦)
BANK_TEST_SERVER=1 uv run pytest -q tests/test_bank_backend.py
BANK_TEST_SERVER=1 uv run --group eval pytest -q tests/test_evals_harness_bank.py   # 하네스 배선(가짜 LLM)
```

`BANK_TEST_SERVER` 가 없으면 이 시험들은 건너뛴다(기존 CI 그대로). `BANK_TEST_SERVER=http://…` 면 이미 떠 있는 은행을 쓴다.

### 에이전트 쪽 연결 규칙(설계서 D1 · D3 · D4)

- **D4 사용자 토큰**: `OrchestrationService` 가 query · propose · revise · approve 입구에서 요청자의 JWT 를 contextvar 에
  건다(`bankapi/session.py`; approve 는 저장된 `request.requester_id` 로). 토큰이 없으면 은행을 부르지 않고
  `BankCredentialsMissingError`. 소유권 사전 검사(`ownership.py`)는 은행 조회 API 를 쓰는 읽기 전용 어댑터
  (`bankapi/repos.py`) — 403 → `NotOwnerError`, 404 → 해당 NotFound. 최종 판단은 실행 때 은행이 다시 한다.
- **D1 멱등 키**: 실행형 호출의 `Idempotency-Key` = Orchestration `request_id`(= tool_call_id). 한 요청이 은행 호출
  여럿이면 `"{request_id}:{순번}"`(지금은 모든 실행형이 호출 하나). 네트워크 오류 · 타임아웃 · 5xx 면 같은 키로 최대 3번
  다시 보내고(짧은 대기), 4xx 는 다시 보내지 않는다. 조회(GET)는 키 없이. 409 `IDEMPOTENCY_KEY_REUSED` →
  `IdempotencyConflictError`.
- **D3 승인 내용 해시**: `PendingRequest.params_hash`(action + 정규화한 params 의 SHA-256, propose · revise 때 갱신)와
  `proposed_params_hash`(처음 제안, revise 해도 그대로)를 JSON · Redis · Postgres 저장소에 함께 저장한다. `approve()` 는
  실행 직전 다시 계산해 다르면 실행하지 않고 `ApprovalMismatchError`. 같은 request_id 로 다른 내용이 `propose()` 에 오면
  `IdempotencyConflictError`(같으면 기존 것 — interrupt 재개로 tool 이 다시 돌 때).

은행 오류 코드 → 에이전트 도메인 예외(`bankapi/mapping.py`):

| 은행 코드 | 도메인 예외 |
|---|---|
| `ACCOUNT_NOT_FOUND` | `AccountNotFoundError` |
| `ACCOUNT_FORBIDDEN` · `CARD_FORBIDDEN` · `REISSUE_REQUEST_FORBIDDEN` · `BILL_FORBIDDEN` (그 밖의 403 도) | `NotOwnerError` |
| `INSUFFICIENT_BALANCE` | `InsufficientBalanceError` |
| `DUPLICATE_NICKNAME` | `DuplicateNicknameError` |
| `SELF_TRANSFER_NOT_ALLOWED` | `AccountSelfTransferError` |
| `BALANCE_CHANGED` | `StaleConditionalTransferError` |
| `CARD_NOT_FOUND` · `CARD_NOT_USABLE` · `CARD_NOT_LOCKED` · `CARD_ALREADY_LOST` · `CARD_NOT_LOST` | `CardNotFoundError` · `CardNotUsableError` · `CardNotLockedError` · `CardAlreadyLostError` · `CardNotLostError` |
| `REISSUE_REQUEST_NOT_FOUND` · `REISSUE_REQUEST_ALREADY_EXISTS` · `REISSUE_REQUEST_NOT_MODIFIABLE` | `ReissueRequestNotFoundError` · `ReissueRequestAlreadyExistsError` · `ReissueRequestNotModifiableError` |
| `BILL_NOT_FOUND` · `BILL_ALREADY_PAID` | `BillNotFoundError` · `BillAlreadyPaidError` |
| `IDEMPOTENCY_KEY_REUSED` | `IdempotencyConflictError` |
| `SAME_BANK` · `RECIPIENT_NOT_FOUND` · `HOLDER_CHANGED` *(3단계)* | `InterbankSameBankError` · `RecipientNotFoundError` · `RecipientHolderChangedError` |
| `INTERBANK_TRANSFER_FORBIDDEN` *(3단계)* | `NotOwnerError` |
| `INVALID_ACCOUNT_NUMBER` *(6단계)* | `InvalidAccountNumberError` |
| `VALIDATION_ERROR`(422 — 금액 0 이하 · 별명 길이) | `ValueError`(원본 도메인과 같음) |
| 그 밖(`PER_TRANSFER_LIMIT_EXCEEDED` · `DAILY_LIMIT_EXCEEDED` · 401 · 5xx · 연결 실패 `BANK_UNAVAILABLE` 등) | `BankApiError(code, message)` |

통합 전과 달라질 수 있는 것: 실패의 `error_type` 은 같지만 `error_message` 는 은행 문구(예: "잔액이 부족합니다. (잔액
500,000원, 필요 …)")다. 새 재발급 신청 id 는 은행이 발급(`reissue-<hex>`, 원본은 tool_call_id). 받는 사람 후보 목록
(`account.list_recipients`, 웹 REST 전용)은 은행 백엔드에서 지원하지 않는다(501).

## 에이전트 도구 ↔ API 대응표

도구는 `src/langgraph_mini/agent/propose_tools.py`(실행형 12 + 조회형 10). 실행형 호출은 2단계에서
승인된 요청 id(예: tool_call_id)를 `Idempotency-Key` 로 쓰면 재시도해도 한 번만 실행된다.

| 도구 | API | 비고 |
|---|---|---|
| `rename_account` | `PATCH /accounts/{id}` `{nickname}` | |
| `transfer_money` | `POST /transfers` | 6단계: `to_id` 가 계좌번호(예: `901-0002-01`)면 먼저 `POST /transfers/inquiry` 로 받는 사람 이름 · 계좌 id 를 받아 승인 카드에 이름을 보이고 그 id 로 이체 |
| `calculate_conditional_transfer` | `GET /accounts/{from_id}` → 이체액 = 잔액 − remaining_balance | 서버 엔드포인트 없음(지시서). 0 이하면 에이전트가 "필요 없음" 안내 |
| `confirm_conditional_transfer` | 위 계산 → `POST /transfers` + `expected_from_balance`=계산 때 잔액 | 잔액이 바뀌었으면 409 `BALANCE_CHANGED` → 다시 계산 · 승인 |
| `transfer_split` | `POST /transfers/split` | |
| `block_card_as_lost` | `POST /cards/{id}/report-lost` | |
| `lock_card_temporarily` | `POST /cards/{id}/lock` | |
| `unlock_card` | `POST /cards/{id}/unlock` | |
| `request_card_reissue` | `POST /cards/{id}/reissue` | 배송지 `집`→`HOME`, `회사`→`WORK`. 신청 id 는 서버가 발급 |
| `change_reissue_delivery_address` | `PATCH /reissue-requests/{id}` | |
| `cancel_card_reissue_request` | `POST /reissue-requests/{id}/cancel` | 지시서 목록에 없어 더함 |
| `pay_bill` | `POST /bills/{id}/pay` `{account_id}` | |
| `pay_bills` | `POST /bills/pay-all` `{account_id, bill_ids}` | |
| `get_account` | `GET /accounts/{id}` | |
| `get_my_accounts` | `GET /accounts` | |
| `get_my_total_balance` | `GET /accounts` 의 `data.total_balance` | |
| `get_transactions` | `GET /accounts/{id}/transactions?...` | 유형 `이체출금`→`TRANSFER_OUT`, `이체입금`→`TRANSFER_IN`, `카드결제`→`CARD_PAYMENT`, `청구서납부`→`BILL_PAYMENT` |
| `get_card` | `GET /cards/{id}` | |
| `get_my_cards` | `GET /cards` | |
| `get_reissue_request` | `GET /reissue-requests/{id}` | 지시서 목록에 없어 더함 |
| `get_reissue_requests_by_card` | `GET /cards/{id}/reissue-requests` | |
| `get_my_unpaid_bills` | `GET /bills?status=unpaid` | |
| `inquire_recipient` *(3단계)* | `POST /interbank/inquiry` | 조회형(승인 없음). 받는 사람 이름. 받는 은행이 이 은행(901)이면 "같은 은행 이체 — transfer_money 에 계좌번호" 안내 *(6단계)* |
| `transfer_to_other_bank` *(3단계)* | `POST /interbank/transfers` (`expected_holder_name` = holder_name) | 실행형. 승인 카드에 은행 · 계좌 · 이름 · 금액. 202 `PENDING` → 결과 "처리 중"(D2) + 후속 확인 거리, 200 `FAILED` → `InterbankTransferFailedError` |

4단계: 다른 은행 이체를 은행에 보냈는데 답을 못 받으면(연결 끊김 · 타임아웃 · 재시도 끝까지 이유 없는 5xx — 은행이 출금을
커밋한 직후 죽었을 수 있음) 실패라고 하지 않고 "처리 중"으로 둔다. 이때는 transfer_id 를 모르므로 후속 확인은
`interbank.resume_transfer` — **같은 Idempotency-Key(request_id)로 같은 요청을 다시 보내** 그 키의 이체 상태를 받는다(은행은
같은 키면 같은 transfer_id 의 지금 상태를 주고, 출금 전에 끊겼으면 그때 한 번 처리한다). 은행이 이유를 밝힌 502
(`HUB_UNAVAILABLE` · `RECEIVER_UNAVAILABLE` · `HUB_REJECTED` — 출금 전 단계)는 지금처럼 실패. 장애 주입 3에서 찾은 빈틈이다
(`평가/metrics.md`).

## 돈이 틀리지 않게 — 멱등 · 잠금 설계

**한 트랜잭션.** 상태를 바꾸는 요청은 모두 `core/idempotency.py` 의 `run_idempotent` 로 실행한다. 하나의 DB 트랜잭션 안에서
① 멱등 키 행 INSERT → ② 업무 작업(SAVEPOINT 안) → ③ 응답을 키 행에 기록 → 커밋. 출금 · 입금 · `transfers` · 거래 내역
(계좌별 `TRANSFER_OUT`/`TRANSFER_IN`) · 멱등 기록이 한 커밋이고, 중간에 예외가 나면 전부 롤백된다.

**행 잠금 순서.** 돈이 움직이는 작업은 관련 계좌를 `SELECT ... FOR UPDATE` 로 **account_id 정렬 순서로 한 행씩** 잠근다
(`AccountRepository.lock_many`). A→B 와 B→A 가 같은 순서(작은 id 먼저)로 잠그므로 교착이 생기지 않는다. 존재 · 소유권 ·
조건부 잔액 · 한도 · 잔액 검사는 모두 **잠근 뒤에** 한다. 청구서 납부는 "계좌 먼저, 그다음 청구서(bill_id 정렬)",
카드 상태 · 재발급은 카드 행(또는 신청 행)을 잠그고 검사한다. 1일 한도 합계도 출금 계좌를 잠근 뒤 계산하므로 같은
계좌의 동시 이체와 엇갈리지 않는다. DB 에서도 `balance >= 0`, `amount > 0` CHECK 로 한 번 더 막는다.

**Idempotency-Key.** 테이블 `idempotency_keys(user_id, key, request_hash, status_code, response_body, created_at)`,
`UNIQUE(user_id, key)`. `request_hash` = SHA-256(메서드 + 경로(쿼리 포함) + 검증을 마친 본문을 기본값까지 채워 키 정렬한 JSON).

- 키 행을 작업과 같은 트랜잭션에서 `INSERT ... ON CONFLICT DO NOTHING` 으로 **먼저** 넣는다. 같은 키가 동시에 오면
  PostgreSQL 이 늦은 쪽 INSERT 를 앞 트랜잭션이 끝날 때까지 기다리게 한다. 앞쪽이 커밋하면 늦은 쪽은 충돌 → 저장된 응답을
  읽어 상태 코드까지 그대로 돌려준다(`Idempotent-Replayed: true`). 실제 작업은 한 번만 실행된다.
- 같은 키 + 다른 요청 → 409 `IDEMPOTENCY_KEY_REUSED`.
- 4xx 업무 오류는 SAVEPOINT 만 되돌리고(작업은 반영 안 됨) 오류 응답을 저장해 같게 돌려준다. 5xx 는 트랜잭션 전체가
  롤백되어 키 행도 남지 않으므로 같은 키로 다시 시도할 수 있다.
- 키가 없으면 400 `IDEMPOTENCY_KEY_REQUIRED`(인증 401 다음, 본문 검증 422 보다 먼저).

**끝 조건 시험** `tests/test_concurrency.py`: 실제 앱(httpx `ASGITransport`)에 `asyncio.gather` 로 동시에 보내고, DB 는 앱의
실제 asyncpg 풀을 쓴다. A(잔액 100,000 에서 15,000 × 10 → 6 성공 · 4 잔액 부족 · 10,000 · +90,000 · 거래 12건 · 음수 없음),
B(같은 키 10건 → 출금 1번 · 응답 10개 같음), C(반대 방향 10건씩 → 교착 없음 · 합 보존), D(분할 + 단건 섞음 → 총합 보존 ·
분할은 전부 아니면 전무)를 각 20번(기본) 되풀이한다. 확인용으로 잠금을 빼면 A · C · D 가, 잠금 순서를 정렬하지 않으면
C · D 가(교착 → 500) 실패하는 것을 봤다.

## langgraph_mini 원본 규칙과 다르게 한 것

| 원본 | 여기 | 이유 |
|---|---|---|
| 조건부 이체 = `calculate` → `confirm(quote)` 두 단계, 다르면 `StaleConditionalTransferError` | `POST /transfers` 의 `expected_from_balance`, 다르면 409 `BALANCE_CHANGED` | 지시서. 계산은 에이전트, 서버는 잠근 뒤 비교만 |
| 일괄 납부: 저장 실패 시 그 건부터 `UNPROCESSED`, 앞서 저장한 건은 유지 | `UNPROCESSED` 없음. 한 트랜잭션이라 저장 실패(5xx)면 전부 롤백 | 한 요청 = 한 트랜잭션 원칙. 잔액 부족 건 건너뛰기 · 이미 낸 건 `COMPLETED`(`already_paid`)는 원본과 같음 |
| 일괄 납부는 `bill_ids` 필수 | `bill_ids` 생략 가능(내 미납 전부) | 편의. 주면 원본과 같음 |
| 이체 한도 없음 | 1회 · 1일 한도(계좌 컬럼). 분할은 대상마다 1회 한도, 합계로 1일 한도 | 지시서 |
| 재발급 `request_id` 를 호출자(tool_call_id)가 넘김 | 서버가 발급 | 중복 방지는 `Idempotency-Key` 가 맡음 |
| 소유권 검사는 orchestration `ownership.py` | 각 서비스 안(없음 404 → 남의 것 403) | 서버가 직접 막아야 함 |
| 상태 전이 · 이미 낸 청구서 등은 예외 클래스 | HTTP 409(상태 충돌), 잔액 · 자기 자신 이체 · 한도는 400 | AvengersBank 코드 규칙 |
| 금액 0 이하 → `ValueError` | 422 | 형식 오류로 봄 |
| 거래 내역 조회 때 카드결제 줄에 카드 정보를 붙임 | `card_id` 만 줌 | 카드 결제를 만드는 API 가 아직 없음 |
| (없음) | 거래 내역에 `balance_after`(직후 잔액) | 감사 · "음수 없음" 검증용 |
| 별명 중복은 서비스에서만 검사 | 서비스 + DB `UNIQUE(user_id, nickname)` | 동시 변경 대비 |
| Enum 값(한국어) | 영문 이름 + 한국어 `*_label` | API 값은 바뀌지 않는 영문 |
| `list_recipients`(받는 사람 후보) | 만들지 않음 | 도구 목록에 없음 |

## 3단계(다른 은행 이체)를 위해 열어 둔 것

1단계에서 `transfers` 에 `kind`(`INTERNAL` / `INTERBANK`) · `to_bank_code` · `to_account_number` 를 열어 두었지만,
3단계는 허브 transfer_id(UUID) · 허브 상태(SENDING · PENDING …) · 재전송 횟수 · 예금주 등 칸이 달라 **따로 표**
`interbank_transfers` 를 두었다(아래). `transfers` 는 지금도 `INTERNAL` + `COMPLETED` 만 쓴다. 1일 한도 합계는
두 표를 더한다(다른 은행 이체는 `FAILED`(되돌림)만 뺀다).

## 허브에 연결하기(3단계 — ClearingHub 참가 은행)

은행 A 는 은행 간 중계 허브(ClearingHub, `C:\Users\jjh7757\dev\clearing-hub`, 규격 `docs/SPEC.md`)에 참가 은행으로
붙는다. **보내는 쪽**(사용자 API `/v1/interbank/*` → 허브 3.2 · 3.3 · 3.4)과 **받는 쪽**(허브가 부르는 `/interbank/*`,
SPEC 4절)을 모두 한다. 허브는 은행 서비스 안에서만 부른다 — LLM 에이전트의 도구로 주지 않는다(SPEC 6절).

### 1) 로컬 허브 띄우기(devserver — 허브 + 가짜 은행 SimBank 902)

운영 허브에는 붙지 않는다. clearing-hub 의 devserver 를 **임시 폴더에서** 띄운다(`.env.dev` · `dev_hub.db` 가 현재 폴더에
생긴다). 8000 포트는 다른 프로젝트가 쓰므로 바꿔 띄운다.

```bash
mkdir -p /tmp/hub-dev && cd /tmp/hub-dev
# BANK_CODE_START=901: 셀프 등록 때 901 부터 배정(902 는 SimBank). 시연용으로 재확인 · 지연을 짧게.
BANK_CODE_START=901 RETRY_INTERVAL_SECONDS=5 SIM_DELAY_SECONDS=8 SIM_UI_PASSWORD=demo \
  uv run --project C:/Users/jjh7757/dev/clearing-hub python -m clearing_hub.devserver --hub-port 8010 --sim-port 8110
```

콘솔에 초대 문구(초대 코드 `inv_…` · 허브 공개키 · 지문)와 관리자 토큰이 나온다(`.env.dev` 의 `ADMIN_TOKEN`).
SimBank 계좌 끝자리: `0001` 정상, `0002` 계좌 없음, `0003` 지연(허브 타임아웃 → 처리 중), `0004` 5xx 두 번 뒤 성공,
`0005` 입금 후 응답 없음. 예금주는 `110-123-0001` 등 모두 `김철수`(고객 `홍길동`은 `110-789-0001`).

### 2) 키 만들기 → 은행 띄우기 → 셀프 등록(SPEC 3.5)

```bash
cd bank
uv run python -m bank_server.hub_register --gen-key        # BANK_SIGNING_KEY=… 한 줄 (개인키 — 커밋 금지)
```

`bank/.env` 에 넣는다(값은 예시 자리):

```
BANK_SIGNING_KEY=<위에서 만든 개인키>
BANK_HUB_PUBLIC_KEY=<초대 문구의 허브 공개키>       # 지문을 초대 문구와 맞춰 본 것
BANK_HUB_URL=http://127.0.0.1:8010
BANK_INTERBANK_WORKER_INTERVAL_SECONDS=3          # 확인 작업 간격(기본 30초, 시연 1~3초)
```

은행을 띄운 상태에서 등록한다(허브가 등록 직후 `/interbank/inquiry` 로 ping 한다):

```bash
uv run alembic upgrade head && uv run python -m bank_server.seed
BANK_ENABLE_TEST_ENDPOINTS=1 uv run uvicorn bank_server.main:app --port 8001     # 다른 창
uv run python -m bank_server.hub_register --invite inv_… --base-url http://127.0.0.1:8001/interbank \
  --hub-url http://127.0.0.1:8010 --hub-fingerprint <초대 문구의 지문>
```

출력의 `ping` 이 `"ok": true` 면 허브 → 은행 서명 검증 · 응답 서명이 맞은 것이다. 출력한 줄 중 **`BANK_BANK_CODE` 와
`BANK_HUB_API_KEY`** 를 `bank/.env` 에 더하고(api_key 는 이 응답에만 있다) 은행을 다시 띄운다. 스크립트는 응답의
`hub_public_key` 로 지문을 직접 계산해 `--hub-fingerprint` 와 맞춰 보고, 응답 서명도 그 키로 검증한다(틀리면 종료 코드 2).

예치금(순채무한도 기본 10억이라 없어도 보낼 수 있지만, 시연은 넣어 둔다 — 정산 · 대사는 이번 범위 밖):

```bash
curl -X POST http://127.0.0.1:8010/admin/reserve/901/deposit -H "X-Admin-Token: <관리자 토큰>" \
  -H "Content-Type: application/json" -d '{"amount": 100000000, "memo": "시연 예치금"}'
```

설정 값(접두어 `BANK_`): `HUB_URL` · `HUB_API_KEY` · `SIGNING_KEY` · `HUB_PUBLIC_KEY`(넷 중 하나라도 없으면 다른 은행
기능은 503) · `BANK_CODE`(허브가 배정한 코드, 기본 901) · `HUB_TIMEOUT_SECONDS`(10) · `HUB_POST_RETRIES`(2, 5xx ·
연결 오류면 같은 transfer_id 로 바로 다시) · `INTERBANK_WORKER_ENABLED`(true) · `INTERBANK_WORKER_INTERVAL_SECONDS`(30) ·
`INTERBANK_SENDING_GRACE_SECONDS`(15) · `INTERBANK_REVIEW_AFTER_SECONDS`(1800) · `INTERBANK_SLOW_INTERVAL_SECONDS`(600).

### 3) 장면 3 · 4 를 에이전트 CLI 로(Gemini — GOOGLE_API_KEY 필요)

```bash
# 루트에서. 승인 대기 · 끝난 요청 · 후속 메시지 거리는 data/bank/*.json
LANGGRAPH_MINI_BACKEND=bank BANK_BASE_URL=http://127.0.0.1:8001 uv run langgraph-mini
```

- 장면 3: `나> 철수한테 902은행 110-123-0001로 5만 원 보내 줘` → 에이전트가 `inquire_recipient` 로 이름(김철수)을 받아
  `transfer_to_other_bank` 를 부르고, 승인 카드(`다른 은행 이체 — 902은행 110-123-0001 받는 사람 김철수, 50,000원 …`)
  → `응` → 완료 안내. (SimBank 예금주는 모두 김철수라 "영희한테 …" 라고 하면 이름이 달라 규칙 7 대로 먼저 되묻는다.)
- 장면 4: `나> 철수한테 902은행 110-123-0003으로 3만 원 보내 줘` → 승인 → "처리 중"(완료라고 하지 않음). 허브가
  SimBank 를 다시 확인해 완료되면(위 설정으로 수십 초 안), 다음 입력을 받기 전에 `봇> [후속 안내] 앞서 처리 중이던
  902은행 110-123-0003 김철수님께 보낸 30,000원 이체가 완료되었습니다.` 가 한 번 출력되고 대화 기록에도 붙는다
  (아무 말이나 입력하거나 빈 줄로 엔터).
- 웹(`api/app.py`, 은행 백엔드)은 `GET /api/threads/{thread_id}/followups` 를 채팅 화면이 4초마다 불러 붙인다(같은 것은 한 번만).

받는 쪽 확인: SimBank 화면 API 로 902 → 901 보내기(`SIM_UI_PASSWORD` 를 준 경우)

```bash
curl -X POST http://127.0.0.1:8110/sim/api/transfers -H "X-Sim-Password: demo" -H "Content-Type: application/json" \
  -d '{"from_account": "110-123-0001", "to_bank": "901", "to_account": "901-0001-02", "amount": 20000}'
```

### 상태 표(보내는 쪽 `interbank_transfers.status`)

| 상태 | 뜻 | 돈 | 넘어가는 조건 |
|---|---|---|---|
| `SENDING`(보내는 중) | 출금을 커밋함. 허브에 보냈는지 아직 모름(보내기 직전 · 보내는 중 · 그 사이 죽음) | 사용자 → 중간 계정 | 허브 POST 응답에 따라 아래로. 같은 키 재요청 · 확인 작업(시작 때 전부, 그 뒤 `SENDING_GRACE` 지난 것)이 **같은 transfer_id 로** 다시 보낸다 |
| `PENDING`(처리 중) | 허브에 보냈지만 결과를 모름 | 중간 계정에 머묾(되돌리지 않음) | 202 `PENDING` · `status` 없는 4xx · 5xx · 타임아웃 · 연결 오류 · 허브 응답 서명 틀림이면 여기로. 확인 작업이 3.4 로 조회: `COMPLETED`/`FAILED` → 아래로, `404 TRANSFER_NOT_FOUND` → 같은 transfer_id 로 다시 POST, 그 밖(`ACCEPTED` · `DELIVERING` · `PENDING` · `UNKNOWN`)은 그대로. 30분 넘으면 `needs_review`(확인 필요) + 10분 간격 |
| `COMPLETED`(완료) | 받는 은행 입금 확인 | 중간 계정 차감(돈이 나감) | 허브 200 + 본문 `status: COMPLETED`(3.3 · 3.4). 끝 |
| `FAILED`(실패) | 받는 은행 · 허브가 거절 | 중간 계정 → 사용자 계좌 되돌림 + 거래 내역 `TRANSFER_IN` | 허브 응답 본문 `status: "FAILED"` **일 때만**(SPEC 3.3). 끝 |

마무리(완료 · 실패)는 이체 행을 잠그고 아직 `SENDING`/`PENDING` 일 때만 바꾼다 — 요청과 확인 작업이 겹쳐도 차감 ·
되돌림은 한 번이다. 잠금 순서는 언제나 **사용자 계좌 → 중간 계정 → 이체 행**(은행 안 이체와 같은 계좌 잠금을 먼저).

보내기 순서(`POST /v1/interbank/transfers`, SPEC 6절): ① 같은 Idempotency-Key 가 이미 있으면 그 transfer_id 의 **지금 상태**
(SENDING 이면 같은 id 로 허브에 보낸 뒤) — 새 transfer_id 는 새 키일 때만 ② [트랜잭션 밖] 허브 수취 조회로 예금주를 다시
확인, `expected_holder_name` 과 다르면 409 `HOLDER_CHANGED` ③ [한 트랜잭션] 계좌 잠금 → 한도 · 잔액 → 출금 · 중간 계정 입금
· `SENDING` 행(새 소문자 UUID v4) · 거래 내역 · 멱등 키 행 → 커밋 ④ 허브 POST(서명) → 위 표대로 ⑤ 지금 상태로 응답.

받는 쪽(`/interbank/*`, SPEC 4절): 허브 서명(`X-Bank-Code: 000`, 허브 공개키, PATH 는 `/receive` 처럼 base_url 뒤
부분)을 원본 바이트로 **입금보다 먼저** 검증, 2xx · 4xx 응답(401 포함)에 이 은행 개인키로 응답 서명. 입금은
`interbank_received.transfer_id` UNIQUE + 입금 기록을 먼저 넣고 계좌를 잠가 잔액 증가 · 거래 내역(`TRANSFER_IN`,
상대 `902:<계좌>`)을 한 트랜잭션으로. 같은 id 가 다시(동시에) 오면 입금하지 않고 200(4xx 로 답하지 않음), 없는 계좌는
404 `ACCOUNT_NOT_FOUND`(기록 안 함 → 4.3 도 404).

### 허브 대사(4단계 — SPEC 10.4 · 10.5 · 10.7)

```bash
uv run python -m bank_server.reconcile --run-id <정산 회차> [--ack] [--json]     # 또는 --latest
```

허브의 정산 회차 대사 파일(`GET /v1/settlements/{run_id}`, 이 은행 몫만)과 은행 A 장부(`interbank_transfers` 보낸 것 ·
`interbank_received` 받은 것)를 transfer_id · 금액으로 맞춰 본다. 어긋남: `HUB_ONLY_SENT`(허브에만 있는 보낸 거래 — 다른 id 로
다시 보낸 것 등) · `NOT_COMPLETED_HERE`(허브는 완료, 은행 A 는 실패 · 처리 중) · `AMOUNT_MISMATCH` · `HUB_ONLY_RECEIVED` ·
`BANK_ONLY_SENT`(마감 전에 완료했는데 허브의 어느 회차에도 없음) · `BANK_ONLY_RECEIVED`. `--ack` 면 맞을 때 ack, 어긋나면
dispute(차이 나는 transfer_id). 종료 코드 0 맞음 · 1 어긋남 · 2 허브 응답을 믿을 수 없음(서명 틀림 등).

은행 A 혼자서는 **허브 ↔ 받는 은행** 어긋남(받는 은행이 입금하지 않고 완료라고 답함 — 은행 A 와 허브 기록은 서로 맞다)을
잡을 수 없다. 그것은 받는 은행 자신의 대사가 잡는다. 정산 회차는 허브 관리자가 만든다(로컬 devserver 는
`POST /admin/settlements/run {"settle_date": "<오늘>"}` — 지금 마감). 장애 주입 실험(`evals/faults`)이 회차를 만들고 이 대사를
돌린다.

### 시험

```bash
cd bank && uv run pytest -q tests/test_interbank_*.py      # 서명 예시 값 · 받는 쪽 · 가짜 허브로 보내기 · 동시성
# 루트: 실제 로컬 허브 devserver + SimBank + 은행 A uvicorn 을 빈 포트로 띄워 장면 3 · 4 · 장애 · 돈의 합
BANK_HUB_TEST=1 uv run pytest -q tests/test_bank_hub.py
```

`BANK_HUB_TEST` 가 없으면 건너뛴다. DB 는 `BANK_HUB_TEST_DATABASE_URL`(기본
`postgresql+asyncpg://postgres@127.0.0.1:55432/bank_hub_test`, 없으면 만들고 비움). clearing-hub 위치는 `CLEARING_HUB_DIR`
(기본 langgraph_mini 옆 `clearing-hub`). devserver 는 임시 폴더에서 `RETRY_INTERVAL_SECONDS=1 RECEIVER_TIMEOUT_SECONDS=1
SIM_DELAY_SECONDS=3 BANK_CODE_START=901` 로 띄우고, 은행 A → 허브 호출은 시험 안의 장애 주입 프록시(허브 5xx · 응답 유실)를
거친다.
