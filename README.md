# langgraph-mini

> 자연어로 계좌 · 카드 · 청구서를 관리하는 LangGraph 에이전트(Gemini)입니다. 잔액이나 상태를 바꾸는 작업은 사용자 승인 뒤에만 실행합니다.

🔗 [서비스 바로가기](https://virtual-financial-services.ai-agent-develop.cloud/chat)

![대화 · 승인 계층](설계초안/4_아키텍처_대화승인계층.svg)

---

## 프로젝트 정보
- 운영: AWS EC2 에 배포한 데모 서비스입니다(전부 가짜 데모 데이터 · 데모 계좌이며 실제 결제 · 개인정보는 아닙니다).
- 화면: 터미널 CLI 와 은행 앱 형태의 웹 화면(대시보드 · 계좌 · 이체 · 카드 · 청구서 + 챗봇)이 같은 백엔드를 씁니다.

## 주요 기능
### 계좌 · 이체
- 잔액 · 거래내역 조회(기간 · 금액 · 유형 필터), 별명 변경
- 즉시 · 조건부(일정액만 남기고) · 분할 이체, 타인 계좌로도 이체

### 카드
- 분실 정지, 일시 잠금 · 해제, 재발급 신청 · 조회 · 수정 · 취소(분실 정지된 카드만)

### 청구서
- 미납 조회(납기 빠른 순), 단건 · 일괄 납부(잔액 부족 건은 건너뛰고 완료 / 실패 / 미처리로 안내)

### 대화 · 승인
- 자연어 승인 · 거절 · 수정("아니, 5만 원만"), 정보가 모자라면 되묻기, 대상이 여럿이면 후보 제시
- "아까 이체가 됐어?" 같은 후속 결과 조회, 재시작 뒤 승인 대기 요청 이어 받기

## 기술 스택
| 분류 | 기술 |
|---|---|
| 에이전트 | LangGraph, LangChain, Gemini(google-genai, langchain-google-genai) |
| 백엔드 | Python 3.13, uv, FastAPI, uvicorn |
| 저장소 | PostgreSQL(psycopg), Redis, JSON 파일(CLI 로컬) |
| 프론트엔드 | 순수 HTML/JS 한 페이지(`api/static/chat.html`) |
| 평가 · 테스트 | LangSmith, openevals, agentevals, pytest |
| 배포 | Docker, GitHub Actions(OIDC), Amazon ECR, SSM, EC2, Caddy, Terraform(ECR) |

## 아키텍처
```
CLI / 웹 화면(챗봇) ── LangGraph Agent (LLM + 22개 tool, ReAct)
                         └─ Propose Tools (제안 전용)
웹 화면(버튼) ────────────┐
                          ▼
              Orchestration Service (승인 · 되묻기 · 복구 · 소유권 검증)
                          ▼  승인 뒤에만
              Account / Card / Billing Service
                          ▼
              Repository → Memory(테스트) / JSON(CLI) / Postgres + Redis(웹)
```
![실제 배포 구조](최종설계자료/9_아키텍처_배포_AWS_실제.svg)

## 기술적 고민
### 상태를 바꾸는 작업은 사용자 승인 뒤에만 실행
- 문제: LLM 이 tool 을 부르는 순간 이체 · 카드 정지가 실행되면 오해 한 번이 곧 돈 문제가 됩니다.
- 해결: 실행형 tool 은 제안만 만들고, Orchestration 이 LangGraph `interrupt` / `resume` 으로 승인을 받은 뒤에 도메인 서비스를 부릅니다. 승인 답은 별도 분류 LLM 이 approve / reject / revise / unrelated 로 해석하고, 재시작 뒤에도 승인 대기 상태만으로는 자동 실행하지 않습니다.
- 결과: 정상 7개 · 실패 7개 시나리오(잔액 부족 · 중복 납부 · 남의 계좌 조회 등)에서 실패가 예외로 새지 않고 구조화된 결과로 돌아오는 것을 확인했습니다. 자동화 테스트 253개(로컬 Postgres/Redis 포함)로 반복 검증합니다.

### 가짜 LLM 테스트 밖의 실제 Gemini 평가
- 문제: pytest 는 가짜 LLM 이라 실제 모델의 판단 오류를 못 잡습니다.
- 해결: LangSmith Golden set 24개 사례와 채점 함수 6종을 만들어 실제 Gemini 2.5 Flash 로 채점합니다.
- 결과: 필수 15개 × 3회 = 45회에서 tool 궤적 · 승인 흐름 · 저장소 상태 · 금지 문구는 45/45 입니다(돈이 잘못 움직인 경우 0건). 승인 전 수정 뒤 "10만 원 이체 완료" 로 잘못 안내하던 버그(5회 중 2회)를 찾아 고친 뒤 5/5 를 확인했습니다.

### tool 이 많으면 응답이 비는 문제
- 문제: 실제 키로 처음 돌렸을 때 단순 조회도 빈 응답이었습니다. tool 을 15개 이상 bind 하면 모델이 `thinking_budget`(기본 -1, 동적)을 다 쓰고 끝났습니다.
- 해결 → 결과: `thinking_budget=1024` 로 고정해 해결했습니다.

## 운영
- 기존 EC2 + Caddy + 공용 Postgres/Redis 를 재사용하고, `main` push 마다 GitHub Actions → ECR → SSM 으로 배포합니다.
- 운영 주소에서 실제 Gemini 로 조회 · 이체 제안 · 자연어 승인 · 잔액 반영까지 확인했고, 잔액 변화는 Postgres 에서 직접 조회해 검증했습니다.

## 더 알아보기
| 문서 | 내용 |
|---|---|
| [설계초안/](설계초안/) | 구현 전 설계(에이전트 · 오케스트레이션 · 구현 가이드라인), 폐기한 배포안 |
| [최종설계자료/폴더_구조.md](최종설계자료/폴더_구조.md) | 소스 트리 · 의존 방향 · 실행 중 발견한 버그 목록 |
| [최종설계자료/도메인_구조.md](최종설계자료/도메인_구조.md) | 엔티티 필드와 Postgres/Redis 매핑 |
| [평가/평가_목록.md](평가/평가_목록.md) · [evals/README.md](evals/README.md) | 평가 사례 24개 설계와 실행 방법 |
| [회고/회고.md](회고/회고.md) | 배운 점 · 어려웠던 점 · 남은 한계 |
| [진행상황.md](진행상황.md) | 설계 결정과 구현 · 배포 경위 |
