# 5단계 작업 지시서 — 약관 RAG · 추적 화면 · docker compose · README

설계서: https://claude.ai/artifact/6vV1ZD4g4MbAUSBMM7Sodn ("사용 장면" 1 · 6, D5, "저장소 · 출처 정리")
앞 단계: `bank/STEP1~4_BRIEF.md`, `bank/README.md`, `evals/README.md`, `평가/metrics.md`

**끝 조건**: 사용 장면 6개가 **docker compose 한 번으로 띄운 로컬 스택**에서 돈다(장면 1 약관 질문 · 2 같은 은행 이체 · 3 다른 은행 이체 · 4 처리 중 → 후속 · 5 승인 직후 에이전트 재시작 · 6 운영자 추적 화면). 실제 Gemini 로 장면을 돌리는 것과 약관 검색의 임베딩 비교는 내가 한다 — 이 작업은 그 준비까지(LLM · 임베딩 API 호출 없이 결정적 시험으로 확인). 시연 영상 · 공개 서버 배포는 이번 범위 밖.

## 가. 약관 검색(RAG) 도구 — 사용 장면 1

원본: `C:\Users\jjh7757\dev\rag-web`(`rag.py` — 청킹 · bm25/similarity/mmr/hybrid · Kiwi 토큰화 · 근거 인용). **검색 부분만** 에이전트 안으로 옮긴다(rag-web 저장소는 고치지 않음, README 에 링크).

문서: `data/terms/*.pdf`(하나은행 공식 사이트 PDF 5개, 사용자 승인으로 내려받음 — 이미 있음). **PDF 는 커밋하지 않는다**(.gitignore). 대신:
- `scripts/fetch_terms.py`(또는 `python -m langgraph_mini.terms.fetch`): 아래 목록(URL · 저장 이름 · sha256 · 문서 이름 · 판 날짜)대로 받아 sha256 확인. sha256 은 지금 있는 파일에서 계산해 목록에 적는다(이 작업 안에서 인터넷으로 다시 받지 말 것).

| 저장 이름 | 문서 | URL |
|---|---|---|
| hana_deposit_basic_2023.pdf | 예금거래 기본약관(2023.3 심의) | https://biz.hanabank.com/cont/download/file/pdf_230411_1.pdf |
| hana_installment_deposit_2016.pdf | 적립식예금 약관(2016) | https://www.hanabank.com/kebhana/news/1431410_104.pdf |
| hana_savings_installment_product.pdf | 정기적금 요약 상품설명서 | https://biz.kebhana.com/cont/pdf/terms/m_saving_installment.pdf |
| hana_efinance_basic_2016.pdf | 전자금융거래 기본약관(2016) | https://www.hanabank.com/kebhana/news/1431421_501.pdf |
| hana_efinance_service_2023.pdf | 전자금융서비스 이용약관(2023.9) | https://image.kebhana.com/cont/common/img/email/email_20230802_01.pdf |

- pypdf 로 글자가 뽑힌다(확인함). 상품설명서는 표가 섞여 줄이 흩어진다.

구현:
- 새 패키지 `src/langgraph_mini/terms/`: 문서 읽기 → 청킹 → 검색. 청킹은 rag-web 의 고정 길이(500/50)를 기준선으로 두고, 약관에 맞는 **조항 단위(제N조 · 표 묶음)** 청킹을 하나 더 만들어 비교할 수 있게. 조각마다 메타데이터: 문서 이름 · 판 날짜 · 쪽 · 조항(있으면).
- 검색 전략: bm25(Kiwi) · similarity(임베딩) · hybrid 를 rag-web 과 같은 뜻으로. **임베딩이 없을 때(키 없음 · 시험) bm25 로 돈다.** 임베딩은 Gemini(모델 이름은 설정, rag-web 기본값을 따름), 조각 해시별 캐시 파일(`data/terms_index/`, .gitignore)로 한 번만 만든다. 이 작업 안에서는 임베딩 API 를 부르지 말 것 — 가짜 임베딩으로 시험.
- 에이전트 도구 `search_terms(query)`(조회형 — 승인 없음, 은행 API 안 부름): 위 k 개 조각을 (문서 이름 · 판 · 쪽 · 조항 · 본문)으로 돌려준다. 시스템 프롬프트에 규칙: 약관 · 상품 질문은 이 도구로, 돌려받은 조각에 있는 것만 말하고 출처를 "(하나은행 ○○ ○쪽 제N조)"처럼 밝힘, 조각에 없으면 모른다고 함, 우리 은행(901)은 가상 은행이고 이 문서는 참고용 실제 은행 약관이라는 것을 숨기지 않음. 계좌 · 이체 도구와 섞어 부르지 않게(약관 질문에 은행 API 0번).
- **검색 평가(LLM 없음)**: `evals/terms/` — 문서를 읽고 질문 10~15개와 정답 근거(문서 · 쪽 · 조항 또는 정답 조각을 가리키는 짧은 인용)를 만든다. **질문 · 정답은 청킹 · 검색을 고치기 전에 먼저 만들어 커밋**하고, 그 뒤 고친 것은 기록에 남긴다(결과 보고 덧대기 금지). 질문은 사용자 말투로(예: "적금 중도 해지하면 이자 어떻게 돼?", "하루에 인터넷뱅킹으로 얼마까지 보낼 수 있어?", "통장 잃어버리면 어떻게 해?"), 약관 문구를 베끼지 말 것. 지표: recall@k(k=3,5) · MRR, 전략 × 청킹별 표. 임베딩이 필요한 칸은 비우고(내가 돌림) 명령을 남긴다.
- golden set 에 약관 사례 몇 개(장면 1 포함 — 은행 API 를 부르지 않음 · 근거 인용 · 문서에 없는 질문엔 모른다고 함)를 더한다. memory · bank 백엔드 모두에서 돈다. 기존 40개 사례와 채점 기준은 바꾸지 말 것(사례 수 단언만 늘림).

## 나. 추적 화면(D5) — 사용 장면 6

추적 ID = D1 의 키(request_id = tool_call_id = 은행 Idempotency-Key → 허브 transfer_id). 운영자가 **한 화면에서** 따라간다:

대화의 그 말 → 승인 카드(params · 승인 내용 해시 · 제안 · 승인 시각 · 답한 말) → Orchestration 결과(성공 · 실패 · 처리 중, 후속 메시지) → 은행 A(멱등 키 기록 · 거래 행 · 다른 은행 이체 행과 상태 변화 · 중간 계정) → 허브(transfer_id, 허브가 보낸 상태, **서명된 요청 · 응답 원문**).

- 은행 A: 운영자용 조회 API(예: `GET /v1/admin/trace/{idempotency_key}`)를 **관리자 토큰**으로(사용자 JWT 와 분리, 설정값). 서명된 허브 요청 · 응답 원문(바이트 · 헤더)을 은행이 아직 보관하지 않으면 다른 은행 이체 호출에 한해 보관하게 한다(SPEC 2.5 권장 · 체크리스트 406줄). 허브 쪽 기록은 허브 devserver 의 기존 관리자 API 로 볼 수 있으면 쓰고, 없으면 은행이 보관한 원문으로 보여 준다(**clearing-hub 는 고치지 않음**).
- 에이전트 웹(`src/langgraph_mini/api/app.py`): 운영자 화면 경로(예: `/ops/trace`, 최근 요청 목록 → 상세). 운영자 토큰(설정값)이 있어야 열림. 화면은 기존 웹 화면 꼴을 따르는 단순 HTML — 새로 꾸미지 말 것. 원문 · 해시는 그대로 보여 주되 비밀(키 · 토큰)은 가린다.
- 시험: 같은 은행 이체 · 다른 은행 이체(완료 · 처리 중 → 완료) · 재시작 복구 뒤 요청 하나를 화면 데이터로 끝까지 이어지는지(허브 시험 픽스처 `evals/hubstack.py` 재사용), 토큰 없으면 401/403.

## 다. docker compose(로컬 전용)

`docker-compose.yml`(기존 `docker-compose.dev.yml` 은 그대로 둠): postgres · 은행 A(마이그레이션 · 시드 · uvicorn) · 허브 devserver + SimBank(`../clearing-hub` 를 빌드 문맥으로, 그 저장소의 Dockerfile · devserver 를 **고치지 않고** 씀 — 안 되면 이 저장소 쪽에 얇은 Dockerfile) · 은행 A 의 허브 셀프 등록(한 번 도는 서비스) · 에이전트 웹(`LANGGRAPH_MINI_BACKEND=bank`).
- `docker compose up` 한 번 → 브라우저로 에이전트 웹. 서명키 · 허브 API 키 · JWT 비밀 · 운영자 토큰은 첫 시작 때 볼륨에 만들고(커밋하지 않음), Gemini 키는 사용자가 루트 `.env` 에 넣은 것을 `env_file` 로만 넘긴다(**`.env` 를 읽거나 출력하지 말 것**). 포트는 5432 · 8000 을 쓰지 말 것(사용 중).
- Docker Desktop 이 꺼져 있다(지금 데몬 없음). 필요하면 켜도 된다(`Start-Process`). 이미지 크기 · 빌드 시간을 보고.
- 확인: compose 스택에서 LLM 없이 — 은행 API 로 같은 은행 · 다른 은행 이체(지연 계좌 포함)가 돌고, 운영자 화면 API 가 그 거래를 이어 보여 주는지(스크립트 `scripts/compose_smoke.py` 등). 끝나면 `docker compose down`(볼륨은 두되 지우는 명령을 README 에).

## 라. README

루트 `README.md` 첫 화면을 이 프로젝트 이야기로: 한 줄 소개, **안전 지표 네 줄**(`평가/metrics.md` 의 장애 7 × 100, safe 0 · ablated 숫자 — 숫자는 그대로 옮기고 표 위치를 단다), 구조 그림(텍스트 · mermaid), compose 로 띄우기, 사용 장면 6개, 평가 돌리는 법, 출처(avengers-bank 구조 · rag-web · clearing-hub · 하나은행 약관 PDF 출처와 "PDF 는 저장소에 없음 · fetch 스크립트", **모의 시스템 — 실제 돈 · 실제 은행과 무관, 901 은 가상 은행**). 기존 README 의 배포 링크 · 내용은 지우지 말고 아래로 옮긴다. 4단계에서 드러난 남은 문제(LLM 이 빠진 계좌번호 · 금액을 지어냄 → 승인 카드가 마지막 방어선)도 "한계"에 정직하게.

## 하지 말 것
- 원격 push, 커밋 뒤 이력 다시 쓰기. clearing-hub · avengers-bank · rag-web · mahjong_* 수정. 운영 허브 · 5432 · 8000 포트.
- LLM · 임베딩 API 호출(Gemini 포함). `.env` 읽기 · 출력. PDF · 키 · 인덱스 커밋.
- 제품 코드에 안전장치 끄는 스위치. 기존 시험 · 사례 기대값 약화.
- 결과를 본 뒤 특정 질문 · 사례에 맞춘 덧대기(청킹 · 프롬프트에 정답 문구 넣기 등).

## 끝낼 때
- 논리 단위 커밋(한국어, 제목 · 빈 줄 · 본문, 끝에 빈 줄 + `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`).
- 보고: 커밋 목록, 검색 평가 질문 목록 · bm25 결과 표(청킹 둘), 내가 돌릴 명령(임베딩 비교 · golden set · compose 에서 장면 1~6), 추적 화면에 실제로 나오는 항목 예시(완료 · 처리 중 각 하나, 비밀은 가림), compose 서비스 · 포트 · 이미지 크기 · 첫 기동 시간, 기존 시험 결과(루트 · 은행 서버 · 허브 · bank — 새 DB 이름으로), 남은 일 · 불확실한 점.
