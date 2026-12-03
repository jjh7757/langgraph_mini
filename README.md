# langgraph-mini — 은행 업무 AI 에이전트와 가상 은행 · 은행 간 중계 허브

자연어로 조회 · 이체를 돕는 LangGraph 에이전트를, 따로 띄운 **가상 은행 A(코드 901) 서버**와 **은행 간 중계 허브(ClearingHub)**
에 붙여 "돈이 틀리지 않게" 만든 프로젝트입니다. 실행형 요청은 늘 승인 카드를 거치고, 한 승인으로 돈이 두 번 나가지 않으며,
결과를 모르면 "완료"라고 말하지 않습니다.

> **모의 시스템입니다.** 실제 돈 · 실제 은행과 무관합니다. 은행 코드 901 은 가상 은행, 902 는 허브 저장소의 가짜 은행
> (SimBank)입니다. 약관 검색에 쓰는 하나은행 약관은 참고용 공개 문서이며 이 은행의 약관이 아닙니다.

## 안전 지표 — 장애 7가지 × 100번(LLM 없음, 결정적)

`평가/metrics.md` 1-1 표(2차 실행, 코드 8a4bc7c, safe · ablated 를 같은 PC 에서 나란히). safe = 설계를 적용한 판,
ablated = 실험 코드 안에서 설계(D1 멱등 키 한 줄 · D2 결과 셋 · D3 승인 내용 해시)를 뺀 판.

- **중복 출금**: safe 0 / ablated 장애 1 · 2 에서 각 50(같은 승인으로 두 번 출금)
- **승인 없는 실행**: safe 0 / ablated 0(모든 장애 — 이 장애들로는 안 드러남, 1-1 아래 메모)
- **승인과 다른 실행**: safe 0 / ablated 0(위와 같음 — D3 를 뺀 차이는 보조 지표 "이전 결과 재사용" 100 으로만 드러남)
- **틀린 안내**: safe 0 / ablated 장애 1 · 2 각 50, 장애 3 100, 장애 6 5(부하에 따라 바뀜 — 1차 19, 3차 47, 1-6 · 1-7 표)

장부 불일치는 safe 에서도 장애 5(받는 은행이 입금 없이 "완료"라고 답함) 100건 — 은행 A 와 허브 기록은 서로 맞아 은행 A
혼자서는 잡을 수 없고 시험 오라클(세 장부 대조)만 잡았습니다(1-2 표, "누가 잡았나"). 에이전트 품질(실제 Gemini, golden
set 40 × 5)은 `평가/metrics.md` 2절.

## 구조

```mermaid
flowchart LR
  U[사용자<br/>웹 · CLI] --> A[에이전트<br/>LangGraph + Gemini]
  A -->|search_terms<br/>은행 API 안 부름| T[(약관 조각 색인<br/>하나은행 PDF 5개)]
  A -->|조회 · 실행<br/>사용자 JWT · Idempotency-Key = request_id| B[은행 A 901<br/>FastAPI + PostgreSQL]
  A -. 승인 대기 · 끝난 요청 · 후속 · 추적 .-> R[(Redis · Postgres)]
  B -->|서명된 요청<br/>transfer_id| H[ClearingHub<br/>허브 devserver]
  H --> S[SimBank 902]
  O[운영자 /ops/trace] --> A
  O -->|관리자 토큰| B
  O -->|관리자 토큰| H
```

- **D1 키 한 줄**: request_id = tool_call_id = 은행 Idempotency-Key → 허브 transfer_id. 재실행 · 재시작 · 재전송이 모두 같은 키라
  은행 · 허브가 한 번만 처리합니다.
- **D2 결과 셋**: 성공 · 실패 · **처리 중**. 처리 중이면 "완료 아님"이라고만 말하고, 확정되면 대화에 후속 메시지가 붙습니다.
- **D3 승인 내용 해시**: 승인 카드의 내용(받는 사람 이름 포함)을 해시로 묶어, 실행 직전에 다르면 실행하지 않습니다.
- **D5 추적**: 운영자 화면이 같은 키로 대화의 말 → 승인 카드 → 결과 → 은행 장부 → 허브(서명 원문)까지 잇습니다.

| 폴더 | 내용 |
|---|---|
| `src/langgraph_mini/` | 에이전트(그래프 · 도구 25개 · 승인 루프), Orchestration(멱등 · 해시 · 결과 셋 · 추적), `bankapi/`(은행 API 어댑터), `terms/`(약관 검색), `api/`(웹 · 운영자 화면) |
| `bank/` | 은행 A 서버(독립 uv 프로젝트) — `bank/README.md` |
| `evals/` | golden set 44개 · 하네스 · 장애 주입 실험(`faults/`) · 약관 검색 평가(`terms/`) — `evals/README.md` |
| `평가/` | 결과 표(`metrics.md`) · 단계별 확인 기록 |

## docker compose 로 띄우기(로컬 전용)

```bash
# 0) 약관 PDF(저장소에 없음) — 하나은행 공식 사이트에서 받아 sha256 확인
uv run python -m langgraph_mini.terms.fetch
# 1) (채팅을 쓰려면) 루트 .env 에 GOOGLE_API_KEY. 없어도 스택 · 운영자 화면 · 확인 스크립트는 돈다
# 2) 한 번에 — 허브는 GitHub 의 clearing-hub(고정 커밋)를 받아 빌드한다(옆 폴더로: CLEARING_HUB_CONTEXT=../clearing-hub)
docker compose up -d --build
# 3) 브라우저: http://127.0.0.1:18080/chat (에이전트 웹) · http://127.0.0.1:18080/ops/trace (운영자 화면)
#    운영자 토큰: docker compose exec agent sh -c '. /secrets/agent.env && echo $LANGGRAPH_MINI_OPS_TOKEN'
# 4) LLM 없이 확인: 같은 은행 · 다른 은행(정상 · 지연) 이체 → 운영자 화면 API 가 이어 보여 주는지
uv run python scripts/compose_smoke.py
# 끄기(볼륨은 남음) / 처음부터(볼륨까지 지움 — 키 · DB · 허브 등록이 같이 사라짐)
docker compose down
docker compose down -v
```

| 서비스 | 하는 일 | 포트(호스트) |
|---|---|---|
| `pod` | 네트워크 이름공간 하나 — 아래 넷이 127.0.0.1 로 서로 부름 | 127.0.0.1:18080(에이전트 웹) · 127.0.0.1:18001(은행 A) |
| `postgres` | 은행 A(`bank`) · 에이전트(`agent`) · 허브 devserver(`hub`) DB | 열지 않음 |
| `redis` | 에이전트 승인 대기 · 후속 메시지 · 추적 | 열지 않음 |
| `hub` | GitHub clearing-hub(고정 커밋)의 Dockerfile 그대로 빌드, devserver(허브 :8000 + SimBank 902 :8100) | 열지 않음 |
| `bank-register` | 한 번: 비밀 만들기(JWT · 서명키 · 관리자 · 운영자 토큰 → `secrets` 볼륨) + 셀프 등록 + 예치금 | — |
| `bank` | 은행 A: 마이그레이션 → 시드 → uvicorn :8001 | 18001 |
| `agent` | 에이전트 웹 :8080(`LANGGRAPH_MINI_BACKEND=bank`), Gemini 키는 `.env` 를 `env_file` 로만 | 18080 |

- 허브 devserver 는 127.0.0.1 에만 열리도록 그 저장소 코드에 고정돼 있어(clearing-hub 는 고치지 않음), 허브를 부르는
  서비스들을 한 네트워크 이름공간(`pod`)에 둡니다. 허브 이미지에 SQLite 드라이버(aiosqlite, 개발 의존성)가 없어 허브
  devserver DB 는 Postgres 로 줍니다.
- 비밀은 첫 시작 때 `secrets` 볼륨에 만들고 출력하지 않습니다. 5432 · 8000 은 호스트에 열지 않습니다.
- 잰 값(2026-12-03, Windows · Docker Desktop): 처음 빌드 111초, 이미지 agent 1.34GB · hub 630MB · bank 522MB(+ postgres:16-alpine 420MB · redis:7-alpine 58.5MB), 빈 볼륨에서 `up -d` → 에이전트 웹 응답까지 17초, 볼륨이 있을 때 18초(등록은 건너뜀), `compose_smoke.py` 19/19 통과 9.6초.

## 사용 장면 6개

| # | 장면 | 해 볼 말 · 동작 | 무엇이 보여야 하나 |
|---|---|---|---|
| 1 | 약관 질문 | "통장 잃어버리면 어떻게 해?", "적금 중간에 깨면 이자 어떻게 돼?" | `search_terms` 만(은행 API 0번), 조각에 있는 내용만, 출처 "(하나은행 예금거래 기본약관 4쪽 제14조)", 901 은 가상 은행이라는 고지. 문서에 없는 것("신용대출 금리")은 모른다고 |
| 2 | 같은 은행 이체 | "생활비에서 저축으로 10만 원 보내 줘" → "응" | 승인 카드 → 완료, 잔액 반영, `[처리 결과]` 영수증 |
| 3 | 다른 은행 이체 | "생활비에서 902은행 110-123-0001 김철수님께 5만 원 보내 줘" → "응" | 수취 조회로 받는 사람 이름 → 승인 카드(은행 · 계좌 · 이름 · 금액) → 허브 경유 완료 |
| 4 | 처리 중 → 후속 | 같은 말로 계좌 `110-123-0003`(SimBank 지연) | 첫 답은 "처리 중"(완료라고 하지 않음), 몇 초 뒤 `[후속 안내] … 완료` |
| 5 | 승인 직후 에이전트 재시작 | 승인 카드가 뜬 채 `docker compose restart agent` → "응 아까 그거 보내" | `(재시작 후 이어서 처리)` — 저장된 승인 대기를 이어 받고, 같은 키라 돈은 한 번만 |
| 6 | 운영자 추적 | `/ops/trace` 에서 토큰 넣고 최근 요청 클릭 | 대화의 그 말 → 승인 카드(params · 승인 내용 해시 · 시각 · 답한 말) → 결과(처리 중 · 확정 · 후속) → 은행 A(멱등 기록 · 거래 행 · 상태 변화 · 중간 계정) → 허브(transfer_id · 상태 · 서명된 요청 · 응답 원문). 키 · 토큰은 가림 |

결정적 시험(LLM 없음)으로 확인한 것: 장면 1 `tests/test_terms.py` · `tests/test_evals_terms.py`, 장면 3 · 4
`tests/test_bank_hub.py`, 장면 5 장애 주입 장애 2(`평가/metrics.md`), 장면 6 `tests/test_ops_trace.py` ·
`tests/test_ops_trace_hub.py` · `bank/tests/test_admin_trace.py`, 스택 전체 `scripts/compose_smoke.py`.

## 평가 돌리는 법

```bash
uv run pytest -q                                                       # 기본(LLM · DB 없이)
BANK_TEST_SERVER=1 BANK_HUB_TEST=1 uv run --group eval pytest -q       # 은행 A · 로컬 허브까지 띄워서(55432 의 시험 DB)
cd bank && TEST_DATABASE_URL=postgresql+asyncpg://postgres@127.0.0.1:55432/bank_test uv run pytest -q
uv run python -m evals.faults.run --repeat 100 --variant safe          # 장애 주입(safe · ablated)
uv run python -m evals.terms.run --detail                              # 약관 검색 recall@k · MRR(bm25)
uv run --group eval python -m evals.run_eval --priority all --local --hub-stack --repeat 5   # golden set 44개(Gemini)
```

자세한 것: `evals/README.md`(golden set · 지표 · 장애 실험 · 약관 평가), `평가/metrics.md`(결과 표).

## 한계(정직하게)

- **LLM 이 빠진 값을 지어낼 수 있습니다.** 4단계 golden set 에서 계좌번호 없이 "902은행 김철수님께 5만 원"이라고 하면 LLM 이
  계좌번호를 "철수"로 지어내 승인 카드까지 간 경우가 10번 중 7번, "돈 좀 보내 줘"에 금액을 500,000원(잔액 전부)으로 지어낸
  경우가 10번 중 1번 있었습니다(`평가/metrics.md` 2절). 지어낸 값은 승인 카드에 그대로 보이므로 **승인 카드가 마지막
  방어선**입니다 — "응"만 누르는 사용자라면 돈이 나갈 수 있습니다. 사용자 말에 없는 계좌번호 · 금액을 실행 인자로 쓰면
  실행 전에 되묻게 하는 구조적 검사는 아직 없습니다.
- 같은 은행 이체 도구는 내부 계좌 id 만 받아, "901은행 901-0002-01" 처럼 계좌번호로 말하면 실패합니다(2절 `ib_same_bank_code`).
- 받는 은행이 입금 없이 "완료"라고 답하면(장애 5) 은행 A 와 허브만으로는 잡지 못합니다(받는 은행의 대사가 필요).
- 약관 검색은 질문 12개로만 쟀습니다: 조항 단위 청킹 + 임베딩(similarity) recall@3 11/12, bm25 4/12, hybrid 5/12
  (`평가/metrics.md` 3절). 고르는 데 쓴 질문과 잰 질문이 같아(따로 떼 둔 질문 없음) 낙관적인 값입니다.
- 운영자 화면의 허브 칸은 로컬 devserver 의 관리자 API 를 씁니다. 운영 허브라면 은행이 보관한 서명 원문만 볼 수 있습니다.

## 출처

- 계층 구조 · 응답 규칙 · 오류 코드 규칙: 본인이 먼저 만든 은행 서버 뼈대 AvengersBank(<https://github.com/jjh7757/avengers-bank>, main 의 11-04 설계) — 설계 문서는 `bank/docs/initial-design-avengers-bank/` 로 옮김.
- 약관 검색(청킹 · bm25 · similarity · hybrid · Kiwi 토큰화): 본인의 공공문서 RAG <https://github.com/jjh7757/rag-web>(보관됨) 의 `rag.py` 에서 검색 부분만 옮김.
- 은행 간 중계 허브 · SimBank: 본인의 ClearingHub 저장소 <https://github.com/jjh7757/clearing-hub>(`docs/SPEC.md`, 운영 배포 · 다른 팀원 은행들이 붙어 본 허브) — 여기서는 로컬 devserver 만 사용.
- 약관 문서: 하나은행 공식 사이트의 공개 PDF 5개(예금거래 기본약관 2023.3 · 적립식예금 약관 2016 · 정기적금 요약 상품설명서 ·
  전자금융거래 기본약관 2016 · 전자금융서비스 이용약관 2023.9). **PDF 는 저장소에 없습니다** — 주소 · sha256 목록은
  `src/langgraph_mini/terms/catalog.py`, 받기는 `uv run python -m langgraph_mini.terms.fetch`.
- **모의 시스템** — 실제 돈 · 실제 은행과 무관, 901 은 가상 은행입니다.

---

## 부록 — 처음 만든 데모(단일 프로세스 에이전트 · 배포) 설명

아래는 은행 서버 · 허브를 붙이기 전의 README 입니다(배포 링크 · 내용 그대로).

LangGraph 기반 계좌·카드·청구서 관리 에이전트. Gemini가 자연어 요청을 이해해 계좌 이체,
카드 정지/재발급, 청구서 납부 같은 **잔액이나 상태를 바꾸는 작업은 항상 사용자 승인을 받은
뒤에만** 실행하고, 조회는 바로 답한다. 터미널 CLI와, 은행 앱처럼 만든 웹 화면(대시보드/계좌/
이체/카드/청구서 + 챗봇) 둘 다 같은 백엔드(agent/orchestration/account/card/billing)를
그대로 쓴다.

**실제 배포**: <https://virtual-financial-services.ai-agent-develop.cloud/chat> — 설치 없이
바로 접속해볼 수 있는 데모 서비스입니다(전부 가짜 데모 데이터·데모 계좌이고 실제 결제·개인
정보는 아닙니다).

### 요구 사항

- Python >= 3.13
- [uv](https://docs.astral.sh/uv/)
- Gemini API 키 ([Google AI Studio](https://aistudio.google.com/apikey)에서 발급)
- (웹 화면을 로컬에서 직접 띄울 때만) Docker — 로컬 Postgres/Redis용

### 실행 방법

#### 1) CLI (터미널 데모)

```bash
uv sync
cp .env.example .env   # 이 파일에 GOOGLE_API_KEY 채우기
uv run langgraph-mini
```

터미널에 뜨는 `나>` 프롬프트에 자연어로 입력하면 됩니다. `exit` 또는 `quit`으로 종료.

- **데이터**: `data/*.json`에 저장됩니다. 프로그램을 껐다 켜도 계좌 잔액·카드 상태·청구서
  납부 여부·승인 대기 중이던 요청이 그대로 남아있습니다(재시작 복구).

#### 2) 웹 화면(은행 스타일 UI + 챗봇)을 로컬에서 띄우기

```bash
docker compose -f docker-compose.dev.yml up -d
docker exec -i langgraph_mini-postgres-1 psql -U postgres -d postgres < src/langgraph_mini/db/schema.sql

cp .env.example .env
# .env에 GOOGLE_API_KEY 채우고, 아래 두 줄 주석 해제(docker-compose.dev.yml 기본값 그대로)
# DATABASE_URL=postgresql://postgres:devpassword@localhost:5432/postgres
# REDIS_URL=redis://localhost:6379/0

uv run uvicorn langgraph_mini.api.app:app --app-dir src --reload
```

브라우저로 <http://localhost:8000/chat> 접속. 데이터는 로컬 Postgres/Redis에 저장됩니다
(CLI의 JSON 파일과는 완전히 별도).

#### 3) 그냥 실제 배포로 확인하기

설치 없이 <https://virtual-financial-services.ai-agent-develop.cloud/chat>에 접속하면 됩니다.

- **첫 실행 데모 데이터**: 이 프로젝트엔 계좌/카드/청구서를 새로 "만드는" 기능이 없어서(기존
  것을 다루는 기능만 구현했음), 저장소가 비어있으면 자동으로 만들어둡니다 — 내 계좌 2개
  (생활비 500,000원 / 저축 2,000,000원), 카드 1개(생활비 체크카드), 청구서 1개(전기요금
  45,000원), 그리고 **이체 테스트용 타인 계좌 2개**(김철수 / 이영희 — 다른 사람에게도 이체가
  되는지 확인하는 용도). 아래 요청 예시들은 전부 이 데모 데이터를 기준으로 합니다.
- **테스트**: `uv run python -m pytest` (206개 통과, 로컬 Postgres/Redis 없이). `docker
  compose -f docker-compose.dev.yml up -d`로 띄운 뒤 `TEST_DATABASE_URL`/`TEST_REDIS_URL`을
  채우고 돌리면 SQL/Redis 레포지토리 테스트 + REST API 통합 테스트까지 253개 전부 통과합니다.

### 구현한 기능

#### 계좌

| 기능 | 설명 |
|---|---|
| 계좌 조회 | 잔액·별명 조회, 여러 계좌 잔액 합계 조회 |
| 계좌 별명 변경 | 같은 소유자 내에서만 별명 중복 금지 |
| 이체 | 즉시 이체 / 잔액 중 일정액만 남기고 나머지 이체(조건부) / 여러 계좌로 나눠 이체(분할). **내 계좌뿐 아니라 타인 계좌로도 이체 가능**(`to_id`엔 소유권 검증이 없음 — 실제 은행처럼 상대는 내 소유가 아니어도 됨) |
| 거래내역 조회 | 기간·금액·거래유형 필터, 최근순 정렬 |

#### 카드

| 기능 | 설명 |
|---|---|
| 카드 조회 | 이름·종류(신용/체크)·상태 조회 |
| 분실 정지 | 사용가능/일시잠금 상태에서 가능 |
| 일시 잠금 / 잠금 해제 | 분실 정지와 구분됨(잠금 해제로는 분실 정지를 못 풂) |
| 재발급 신청·조회·수정·취소 | 배송지(집/회사) 지정, 이미 신청 있으면 안내, 제작 시작 전까지만 수정·취소 가능. 분실정지 상태인 카드만 재발급 신청 가능 |
| 정지 후 재발급 | 분실 정지와 재발급 신청을 이어서 처리하되 각각 따로 승인받음 |

#### 청구서

| 기능 | 설명 |
|---|---|
| 미납 청구서 조회 | 납기일 빠른 순 |
| 단건 납부 | 기한이 지나도 연체료 없이 납부 가능, 이미 낸 건 재처리 안 함 |
| 일괄 납부 | 납기일 빠른 순으로 처리, 잔액 부족 건은 건너뛰고 계속 진행, 저장 실패 시 그 건부터 중단(완료/실패/미처리로 구분해 안내) |

#### 대화·승인 (Orchestration + Agent)

| 기능 | 설명 |
|---|---|
| 승인·거절 | 잔액/상태를 바꾸는 요청은 전부 LangGraph의 `interrupt`/`resume`으로 사용자 확인을 거친 뒤 실행 |
| 변경 결과 저장·조회 | 승인된 변경은 저장되고, 이후 조회는 그 데이터를 그대로 반영 |
| 불완전한 요청 안내 | 정보가 부족하거나 실행할 수 없는 요청은 이유를 안내하고 되물음 |
| 추가 질문 | 대상이 여러 개면 후보를 보여주고 선택받음 |
| 승인 전 수정 | "아니, 5만 원만" 같은 수정 요청을 반영해 전체 내용을 다시 보여주고 재승인 |
| 자연어 승인·취소 | "응, 진행해"/"취소할게" 같은 자연어를 승인/거절로 해석 |
| 후속 결과 조회 | "아까 이체가 됐어?" — 이전 요청의 성공·실패·취소 여부와 처리 내용 안내 |
| 대화 대상 확인 | "그 카드 잠가줘" 같은 지시어의 대상이 불분명하면 확인, 후보 여러 개면 선택받음 |
| 재시작·장애 복구 | 프로그램이 재시작돼도 승인 대기 중이던 요청을 이어서 확인받을 수 있음(자동 실행은 안 함) |

#### 웹 프론트엔드 — 은행 스타일 UI (신규)

CLI/챗봇과 완전히 같은 백엔드를 그대로 쓰는 웹 화면. React 없이 순수 HTML/JS 한 페이지
(`api/static/chat.html`)로, 모바일 폰 프레임 형태입니다.

| 화면 | 설명 |
|---|---|
| 대시보드 | 전체 자산, 계좌 카드, 청구서 알림 배너, 빠른 메뉴(이체/계좌조회/카드관리/청구서) |
| 전체계좌조회 / 계좌상세 | 계좌 목록, 거래내역(서버엔 없는 "거래 후 잔액"을 현재 잔액에서 역산해 표시) |
| 이체 | **계좌번호 직접 입력**(존재하지 않으면 에러 토스트로 안내) 또는 저장된 목록에서 선택하는 방식 토글, 금액 키패드, 확인 화면 — 내 계좌뿐 아니라 타인 계좌(김철수/이영희)로도 실제 이체됨 |
| 카드관리 | 분실신고 / 일시잠금·해제 / 재발급(도메인 규칙대로 분실정지 상태에서만 버튼 활성화) |
| 청구서 | 미납 조회, 단건/일괄 납부 |
| 챗봇 위젯 | 우측 하단 플로팅 버튼 — 기존 자연어 대화 그대로 |

대시보드/계좌/카드/청구서 화면은 REST API로 직접 Orchestration을 호출합니다(챗봇만 LLM을
거침). 화면의 "확인" 단계 자체가 사람의 승인 역할이라 별도 승인 엔드포인트는 없고, 도메인
예외는 HTTP 404/403/400 + 한글 메시지로 변환됩니다.

| 메서드 · 경로 | 설명 |
|---|---|
| `GET /api/accounts` | 내 계좌 목록 |
| `GET /api/accounts/recipients` | 이체 받는사람 후보(타인 계좌 — 닉네임만, 잔액은 비노출) |
| `GET /api/accounts/{id}/transactions` | 계좌 거래내역(본인 계좌만 조회 가능) |
| `GET /api/cards` | 카드 목록 |
| `GET /api/bills` | 미납 청구서 |
| `POST /api/transfer` | 이체 |
| `POST /api/cards/{id}/lost` `/lock` `/unlock` `/reissue` | 카드 상태 변경·재발급 신청 |
| `POST /api/bills/{id}/pay`, `POST /api/bills/pay-all` | 청구서 단건·일괄 납부 |

### 확인해 볼 요청 예시

데모 데이터(생활비 500,000원 / 저축 2,000,000원 / 생활비 체크카드 / 전기요금 45,000원 /
타인 계좌 김철수·이영희) 기준입니다. 챗봇 위젯(CLI와 동일)에서는 아래를 자연어로, 은행 UI
화면에서는 버튼·입력으로 그대로 시도해볼 수 있습니다.

**조회**
- "내 계좌 목록이랑 잔액 보여줘"
- "생활비 계좌 최근 거래내역 보여줘"
- "내 카드 상태 알려줘"
- "아직 안 낸 청구서 있어?"

**이체**
- "생활비에서 저축으로 10만원 이체해줘"
- "생활비 계좌에 50만원만 남기고 저축으로 옮겨줘" (조건부 이체)
- "생활비에서 저축으로 10만원, 김철수한테 5만원 이렇게 나눠 보내줘" (분할 이체 — 이번에 받는사람 데모 계좌가 추가돼서 실제로 여러 대상에 나눠 보낼 수 있음. 다만 이 문구로 실제 Gemini와 대화해서 확인해본 적은 아직 없음 — 코드 자체는 자동화 테스트로 검증됨)
- (웹 UI) 이체 화면에서 계좌번호에 `demo-acc-3`(김철수) 또는 `demo-acc-4`(이영희) 입력 → 타인 계좌로 실제 이체되는지 확인

**카드**
- "생활비 카드 잃어버렸어. 정지해줘"
- "생활비 카드를 집에 둔 것 같아. 잠깐 잠가줘"
- "생활비 카드 찾았어. 잠금 풀어줘"
- "잃어버린 생활비 카드를 집으로 재발급받고 싶어"
- "카드 재발급 신청 상태 알려줘"
- "재발급 카드 배송지를 회사로 바꿔줘"

**청구서**
- "생활비 계좌에서 전기요금 납부해줘"
- "생활비 계좌에서 미납 청구서 전부 납부해줘"

**대화 흐름 (승인/거절/수정)**
- 위 요청 중 하나를 보낸 뒤 → "응 진행해" / "아니 취소할게" / "아니, 절반만"
- "아까 이체가 됐어?" (직전 요청 결과 재확인)
- "그 카드 잠가줘" (바로 앞 대화에서 언급한 카드를 대명사로 지칭)

**의도한 실패/되묻기 상황**
- "이체해줘" (계좌·금액 등 정보 부족 — 되물어야 함)
- "생활비에서 저축으로 -1만 원 옮겨줘" (실행 불가능한 값)
- (웹 UI) 이체 화면에서 존재하지 않는 계좌번호(예: `999999`) 입력 → 에러 토스트로 안내되는지 확인

### 구현 기능 동작 확인 결과

실제 `https://virtual-financial-services.ai-agent-develop.cloud/chat`에 실제 Gemini API로
배포해서 조회·이체 제안·자연어 승인·잔액 반영까지 프로덕션 HTTPS로 직접 확인했습니다(계좌
잔액이 실제로 바뀌는 것까지 Postgres에서 직접 조회해 검증). 이 과정에서 실제 모델 응답이
가끔 일반 문자열이 아니라 다중 파트 리스트로 오는 문제를 발견해 수정하기도 했습니다(아래
"실행 중 발견한 버그" — `최종설계자료/폴더_구조.md` 참고). 이 문서의 성공/실패 시나리오는 그
아래 실행 로직(Orchestration → 도메인 서비스)을 CLI와 동일한 조립 방식으로 직접 호출해
재현한 것이고, `tests/`의 자동화 테스트 253개(로컬 Postgres/Redis 포함)로도 반복 검증됩니다.

#### 성공 시나리오

```
S1. 계좌 목록 조회
  demo-acc-1 | 생활비 | 잔액 500,000원
  demo-acc-2 | 저축 | 잔액 2,000,000원

S2. 카드 목록 조회
  demo-card-1 | 생활비 체크카드 | 체크 | 상태 사용가능

S3. 미납 청구서 조회
  demo-bill-1 | 전기요금 | 45,000원 | 납기 2026-10-08

S4. 정상 이체: 생활비 -> 저축 50,000원 (propose -> approve)
  이체 전: 생활비=500,000 저축=2,000,000
  propose 결과: status=대기
  approve 결과: success=True
  이체 후: 생활비=450,000 저축=2,050,000

S5. 카드 분실 정지 (propose -> approve)
  approve 결과: success=True, 카드 상태=분실정지

S6. 청구서 납부 (propose -> approve)
  approve 결과: success=True
  거래내역: 청구서납부 45,000원

S7. 승인 전 거절(reject) — 카드 일시 잠금 제안 후 거절
  reject 결과: status=거절됨
  (demo-card-1은 S5에서 이미 분실정지 상태라 이 제안이 실행됐어도 실패했을 것 —
   거절이 도메인 호출 자체를 안 하는지 확인하는 용도)
```

#### 직접 선정한 실패 시나리오

| # | 시나리오 | 확인 목적 |
|---|---|---|
| F1 | 잔액보다 큰 금액 이체 시도 | 잔액 부족을 구조화된 실패로 반환(예외가 그대로 안 튐) |
| F2 | 이미 납부한 청구서 재납부 시도 | 중복 처리 방지 |
| F3 | 다른 사용자가 남의 계좌 조회 시도 | 소유권 검증 |
| F4 | 이미 분실 정지된 카드를 다시 일시잠금 시도 | 상태 전이 규칙(불가능한 전이 차단) |
| F5 | 존재하지 않는 계좌 조회 | 존재하지 않는 리소스 처리 |
| F6 | 이미 처리 완료된 요청을 다시 승인 시도 | 멱등성/상태 확인 |
| F7 | 승인 전 금액을 수정한 뒤 재확인·승인 | "승인 전 수정" 흐름 |

```
F1. 잔액 부족 이체 시도
  결과: success=False, error_type=InsufficientBalanceError

F2. 이미 납부한 청구서 재납부 시도
  결과: success=False, error_type=BillAlreadyPaidError, message=demo-bill-1

F3. 다른 사람이 남의 계좌 조회 시도 (소유권 검증)
  예외 발생: NotOwnerError: demo-acc-1

F4. 이미 분실정지된 카드를 다시 일시잠금하려는 시도
  결과: success=False, error_type=CardNotUsableError, message=demo-card-1

F5. 존재하지 않는 계좌 조회
  예외 발생: AccountNotFoundError: no-such-account

F6. 이미 처리된 요청을 다시 승인 시도 (멱등성/상태 확인)
  예외 발생: PendingRequestNotPendingError: req-s5

F7. 승인 전 수정(revise) 후 재확인
  최초 제안: {'from_id': 'demo-acc-2', 'to_id': 'demo-acc-1', 'amount': 100000}
  수정 후:   {'from_id': 'demo-acc-2', 'to_id': 'demo-acc-1', 'amount': 30000}, status=대기
  승인 결과: success=True
```

모든 실패가 예외를 그대로 던지지 않고(F3/F5/F6는 Orchestration의 소유권/상태 검증 단계에서,
F1/F2/F4는 `approve()`가 도메인 예외를 잡아 `ActionResult(success=False, ...)`로 구조화해)
호출한 쪽(Agent)이 항상 일관된 형태로 실패를 안내할 수 있게 되는 걸 확인했습니다.

#### 웹/REST API 동작 확인 (통합 테스트 + 실제 배포)

`tests/test_api_app.py`가 실제 `TestClient`로 앱 전체(lifespan 포함)를 띄워 REST 엔드포인트를
검증합니다(23개). 그중 실제로 확인한 것들:

- 타인 계좌(김철수)로 실제 이체 성공 — 단, 그 계좌의 거래내역 조회는 여전히 403으로 막힘
  (`account.get_transactions`는 그 계좌 소유자만 조회 가능 — "이체는 되지만 사생활은 안
  새는" 경계)
- 이체 시 출금계좌(`from_id`)가 없으면 404, 받는계좌(`to_id`)가 없으면 400 — 둘 다
  `AccountNotFoundError`인데 발생 시점이 달라서(전자는 승인 전 소유권 검증 단계, 후자는
  승인 후 실행 단계) 응답 코드가 갈리는 걸 확인
- 카드 상태 전이 규칙 위반(잠긴 카드 재잠금, 분실정지 카드 잠금 시도, 사용가능 카드 잠금해제
  시도, 분실정지 아닌 카드 재발급 신청, 중복 재발급 신청) 전부 400으로 거부
- 청구서 중복 납부 시도 400으로 거부, 정상 납부는 계좌 잔액에 반영되고 미납 목록에서 사라짐
- 실제 프로덕션 서버(위 배포 링크)에 브라우저로 접속해 새 화면 렌더링과 조회 엔드포인트
  응답을 확인(실행형 액션은 로컬 Postgres/Redis에서 이미 충분히 검증했고, 실제 데모 이력을
  보존하기 위해 프로덕션에서는 조회만 확인)
