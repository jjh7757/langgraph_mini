# 1단계 작업 지시서 — 은행 서버 채우기

설계서: https://claude.ai/artifact/6vV1ZD4g4MbAUSBMM7Sodn ("은행 AI 에이전트 통합 프로젝트 설계서")
전체 목표: langgraph_mini 에이전트가 나중에(2단계) 자기 도메인 코드를 직접 부르는 대신 **이 은행 서버의 HTTP API** 를 부르게 된다.
1단계는 그 은행 서버(은행 A, 코드 901)를 만든다. 에이전트 코드(`src/langgraph_mini/`)는 이번 단계에서 건드리지 않는다.

## 위치와 형태

- 저장소: `C:\Users\jjh7757\dev\langgraph_mini`, 브랜치 `feat/bank-server` (이미 만들어 둠)
- 새 폴더 `bank/` 를 **독립 uv 프로젝트**로 만든다: `bank/pyproject.toml`, `bank/src/bank_server/...`, `bank/tests/`, `bank/alembic/`
- Python 3.13, FastAPI, SQLAlchemy 2 async, PostgreSQL, Alembic, pydantic v2, JWT(PyJWT 등), pytest
- 비동기 드라이버는 **asyncpg** (Windows 에서 psycopg 비동기는 이벤트 루프 문제가 있음)

## 따를 구조 (참고 저장소는 읽기만)

- `C:\Users\jjh7757\dev\avengers-bank` — 팀 작업. **계층 구조 · 응답 규칙 · 오류 코드 규칙을 따른다**(코드를 통째 복사하지 말고 같은 짜임으로 새로 씀).
  - `router → service → repository` 계층, `domains/<이름>/{models,schemas,repository,service,router}.py`
  - 성공 `{"data": ..., "message": ...}`, 실패 `{"error": {"code": "INSUFFICIENT_BALANCE", "message": "...", "details": []}}`
  - HTTP: 400 처리 불가 · 401 인증 · 403 남의 것 · 404 없음 · 409 충돌 · 422 형식
  - `docs/API_ENDPOINTS.md`, `docs/ERD.md` 를 읽고 맞출 수 있는 건 맞춘다
- `C:\Users\jjh7757\dev\langgraph_mini\src\langgraph_mini\{account,card,billing}` — **도메인 규칙의 원본**. 아래 규칙은 여기 있는 것을 그대로 옮긴다:
  - 계좌: 출금 · 입금, 잔액 부족, 자기 자신 이체 금지, 분할 이체(검증을 다 끝낸 뒤 하나도 안 건드린 상태에서 실행, 일부만 반영 금지), 조건부 이체의 "계산 시점 잔액과 다르면 거절"
  - 카드: 상태 전이 규칙(사용가능 · 일시잠금 · 분실정지, 재발급 신청 · 배송지 변경, 중복 재발급 신청 금지)
  - 청구서: 미납 조회, 단건 납부, 이미 낸 건 재납부 금지, 일괄 납부(납기 빠른 순, 잔액 부족 건 건너뜀)
  - 거래 내역: 이체 한 건마다 계좌별 TRANSFER_OUT / TRANSFER_IN 두 건
- `C:\Users\jjh7757\dev\clearing-hub` — 3단계에서 붙일 허브. 이번엔 **읽기만**. 이체 테이블에 나중에 "다른 은행 이체" 상태(보냄 · 완료 · 실패 · 처리 중)를 더할 수 있게만 열어 둔다(지금 구현하지 않음).

## 만들 API (모두 `/v1` 아래, 🔒 = Bearer JWT 필요)

| 묶음 | 엔드포인트 |
|---|---|
| users | `POST /users/signup`, `POST /users/login`(JWT), `GET /users/me` 🔒 |
| accounts | `GET /accounts` 🔒 내 계좌, `GET /accounts/{id}` 🔒, `GET /accounts/{id}/transactions` 🔒, `PATCH /accounts/{id}` 🔒 별명 변경 |
| transfers | `POST /transfers` 🔒 즉시 이체, `POST /transfers/split` 🔒 분할 이체 |
| cards | `GET /cards` 🔒, `GET /cards/{id}` 🔒, `POST /cards/{id}/lock` · `/unlock` · `/report-lost` 🔒, `POST /cards/{id}/reissue` 🔒, `GET /cards/{id}/reissue-requests` 🔒, `PATCH /reissue-requests/{id}` 🔒 배송지 변경 |
| bills | `GET /bills?status=unpaid` 🔒, `POST /bills/{id}/pay` 🔒, `POST /bills/pay-all` 🔒 |

- 이름 · 경로는 langgraph_mini 의 도구(`src/langgraph_mini/agent/propose_tools.py`)와 기능이 1:1 로 대응되게 고른다. 어긋나면 도구 쪽 기능을 기준으로 맞추고 README 에 대응표를 남긴다.
- 받는 계좌는 내 것이 아니어도 된다(소유권은 **출금 계좌만** 검사). 남의 계좌 상세 · 거래 내역 조회는 403.
- 조건부 이체는 서버 엔드포인트로 따로 만들지 않는다. 대신 `POST /transfers` 에 선택 필드 `expected_from_balance` 를 둔다: 주어졌는데 실행 시점 출금 계좌 잔액과 다르면 409 `BALANCE_CHANGED`. (에이전트가 계산 → 사용자 승인 → 이 필드로 실행)
- 1회 한도 · 1일 한도는 계좌 컬럼으로 두고 이체 시 검사(400 `PER_TRANSFER_LIMIT_EXCEEDED` / `DAILY_LIMIT_EXCEEDED`). 기본값은 넉넉하게.

## 이번 단계의 핵심: 돈이 틀리지 않게

1. **한 트랜잭션 이체.** 출금 · 입금 · 거래 내역 기록 · 멱등 기록이 하나의 DB 트랜잭션. 중간 실패 시 전부 롤백.
2. **행 잠금.** 관련 계좌를 `SELECT ... FOR UPDATE` 로 잠그되, **계좌 id 정렬 순서**로 잠가 교착을 피한다. 잔액 검사는 잠근 뒤에.
3. **Idempotency-Key.** 상태를 바꾸는 모든 POST/PATCH(이체 · 분할 이체 · 카드 상태 · 재발급 · 납부 · 일괄 납부 · 배송지 변경)는 `Idempotency-Key` 헤더 필수(없으면 400 `IDEMPOTENCY_KEY_REQUIRED`).
   - 테이블 `idempotency_keys(user_id, key, request_hash, status_code, response_body, created_at)`, `UNIQUE(user_id, key)`.
   - 같은 키 + 같은 요청(메서드 · 경로 · 정규화한 본문의 해시) → 처음 응답을 그대로 다시 돌려줌(상태 코드 포함), 실제 작업은 다시 하지 않음. 응답 헤더 `Idempotent-Replayed: true`.
   - 같은 키 + 다른 요청 → 409 `IDEMPOTENCY_KEY_REUSED`.
   - **동시에 같은 키 두 개**가 와도 실행은 한 번: 멱등 행을 작업과 같은 트랜잭션에서 먼저 INSERT 해 UNIQUE 로 막고, 늦게 온 쪽은 앞 트랜잭션이 끝난 뒤 저장된 응답을 돌려준다.
   - 실패 응답(4xx 업무 오류)도 저장해 같게 돌려준다. 5xx 는 저장하지 않는다(롤백되므로 재시도 가능).
4. 금액은 정수(원), 0 이하 · 음수는 422/400.

## 시드 데이터

langgraph_mini 의 `src/langgraph_mini/agent/demo_data.py` 와 **같은 id · 이름 · 잔액**으로 넣는 스크립트(`uv run python -m bank_server.seed`). demo-user(생활비 demo-acc-1 500,000 / 저축 demo-acc-2 2,000,000 / demo-card-1 / demo-bill-1 전기요금 45,000 …), 다른 사용자들도 그대로. 시드 사용자 비밀번호는 시드 파일 안의 시험용 값으로 두고 README 에 적는다. 2단계에서 golden set 을 같은 데이터로 돌리기 위해서다.

## 시험 (반드시 실제 PostgreSQL 로)

- 시험 DB: `TEST_DATABASE_URL=postgresql+asyncpg://postgres@127.0.0.1:55432/bank_test` (이 컴퓨터에 띄워 둔 시험 전용 클러스터, 비밀번호 없음. `bank_test` DB 는 없으면 만든다). 다른 포트의 PostgreSQL(5432)은 건드리지 말 것.
- 단위 · API 시험: 회원 · 로그인, 소유권 403, 잔액 부족, 자기 자신 이체, 한도, 분할 이체 전부 아니면 전무, `expected_from_balance` 불일치 409, 카드 상태 전이 각 경우, 청구서 재납부 금지 · 일괄 납부, 멱등 재생 · 키 재사용 409 · 키 없음 400.
- **끝 조건 시험(`tests/test_concurrency.py`)** — 실제 서버 앱에 비동기로 동시에 보낸다(httpx AsyncClient + ASGITransport 또는 uvicorn 을 띄워서; 둘 다 DB 연결은 실제 풀이어야 의미가 있음):
  - A: 잔액 100,000 계좌에서 서로 다른 키로 15,000 원 이체 10건 동시 → 성공 정확히 6건, 실패 4건(잔액 부족), 최종 잔액 10,000, 어떤 순간에도 음수 없음, 받는 쪽 합계 +90,000, 거래 내역 12건.
  - B: **같은 키**로 같은 이체 10건 동시 → 출금 1번, 응답 10개가 모두 같은 내용.
  - C: 두 계좌 사이 서로 반대 방향 이체 10건씩 동시 → 교착 없이 끝남, 두 계좌 잔액 합 보존.
  - D: 분할 이체와 단건 이체를 섞어 동시에 → 돈의 총합 보존.
  - 각 시험을 적어도 20번 반복해도 통과해야 한다(파라미터나 루프로).
- 기존 langgraph_mini 시험은 건드리지 말고, 마지막에 루트에서 `uv run pytest -q` 가 예전처럼 도는지만 확인(DB 없으면 건너뛰는 것 포함).

## 하지 말 것

- `src/langgraph_mini/` 수정, 원격 push, 다른 저장소(avengers-bank · clearing-hub · mahjong_*) 수정.
- 5432 포트 PostgreSQL 접속, 비밀번호 추측.
- 다른 은행 이체 · 허브 연동(3단계), 에이전트 연결(2단계).

## 끝낼 때

- `bank/README.md`: 실행 방법(로컬 DB, alembic, seed, uvicorn), API 표, 에이전트 도구 ↔ API 대응표, 멱등 · 잠금 설계 요약, 그리고 **"계층 구조와 응답 규칙은 AvengersBank 팀 프로젝트(https://github.com/jjh7757/avengers-bank)를 따름, 이 폴더의 구현은 본인"** 출처 줄.
- 논리 단위로 커밋 몇 개(한국어 메시지, 이 저장소 기존 커밋 말투). 각 커밋 메시지 끝에 빈 줄 + `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- 보고: 만든 파일 목록, 시험 개수와 결과, 끝 조건 시험 A~D 의 반복 횟수와 결과 숫자, 원본 규칙과 다르게 한 부분과 이유, 남은 일.
