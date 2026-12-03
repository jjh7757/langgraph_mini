# 은행 A 서버 (코드 901)

langgraph_mini 에이전트가 2단계부터 자기 도메인 코드 대신 부르게 될 **은행 HTTP API**.
FastAPI + SQLAlchemy 2(async, asyncpg) + PostgreSQL + Alembic, Python 3.13. 이 폴더는 독립 uv 프로젝트다.

> 계층 구조와 응답 규칙은 AvengersBank 팀 프로젝트(https://github.com/jjh7757/avengers-bank)를 따름, 이 폴더의 구현은 본인.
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
| bills | GET | `/bills?status=unpaid` | 🔒 | 청구서(납기 빠른 순). `status` = `unpaid` · `paid` · 생략(전부) |
| | POST | `/bills/{id}/pay` | 🔒🔑 | 단건 납부 `{account_id}` |
| | POST | `/bills/pay-all` | 🔒🔑 | 일괄 납부 `{account_id, bill_ids?}`(생략하면 내 미납 전부) |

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

## 에이전트 도구 ↔ API 대응표

도구는 `src/langgraph_mini/agent/propose_tools.py`(실행형 12 + 조회형 10). 실행형 호출은 2단계에서
승인된 요청 id(예: tool_call_id)를 `Idempotency-Key` 로 쓰면 재시도해도 한 번만 실행된다.

| 도구 | API | 비고 |
|---|---|---|
| `rename_account` | `PATCH /accounts/{id}` `{nickname}` | |
| `transfer_money` | `POST /transfers` | |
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

`transfers` 에 `kind`(`INTERNAL` / `INTERBANK`), `status`(`COMPLETED` / `SENT` · `PENDING` · `FAILED`),
`to_bank_code`(기본 901), `to_account_number`(다른 은행 계좌), `to_account_id` NULL 허용(은행 안 이체만 CHECK 로 필수)을
두었다. 지금은 `INTERNAL` + `COMPLETED` 만 쓴다. 1일 한도 합계는 `FAILED` 를 뺀 상태를 센다.
