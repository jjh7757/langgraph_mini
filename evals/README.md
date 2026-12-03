# evals — 실제 LLM으로 Agent 품질을 채점하는 평가

`tests/`(pytest, 가짜 LLM, 로직 검증)와 달리 **실제 Gemini**로 Agent를 돌려 LangSmith Experiment로 채점한다.
API 비용과 키가 필요해서 pytest와 분리했다. 사례 설계와 근거는 [평가/평가_목록.md](../평가/평가_목록.md).

## 준비

```bash
uv sync --group eval        # openevals, agentevals 설치 (eval 전용 그룹 — 런타임 의존성에는 안 들어감)
```

프로젝트 루트 `.env`에 다음을 넣는다 (`.env`는 git에 올라가지 않는다).

| 변수 | 필수 | 설명 |
|---|---|---|
| `GOOGLE_API_KEY` | 예 | Agent와 judge가 쓰는 Gemini 키 |
| `LANGSMITH_API_KEY` | LangSmith 모드에서 | Experiment 기록용. `--local`이면 불필요 |
| `GEMINI_MODEL` | 아니오 | 평가할 모델 (기본 `gemini-2.5-flash`) |
| `EVAL_JUDGE_MODEL` | 아니오 | 채점 모델. 안 넣으면 Agent와 같은 모델(자기 답변에 관대할 수 있어 분리 권장) |

## 실행

```bash
uv run --group eval python -m evals.run_eval                            # 필수 사례 15개
uv run --group eval python -m evals.run_eval --priority all             # 권장 포함 24개
uv run --group eval python -m evals.run_eval --cases transfer_approve,transfer_reject
uv run --group eval python -m evals.run_eval --repeat 3                 # 비결정성 대비 3회 반복
uv run --group eval python -m evals.run_eval --local                    # LangSmith 없이 콘솔에만 출력
```

처음에는 `--local --cases accounts`로 키와 도구 설정부터 확인하는 것을 권장한다.

### 은행 백엔드 · 허브 · 영수증(4단계)

```bash
# 로컬 허브 + SimBank(902) + 은행 A 를 임시 폴더 · 빈 포트로 띄워 40개 전부(끝나면 모두 끔)
#   은행 DB: EVAL_HUB_DATABASE_URL(기본 postgresql+asyncpg://postgres@127.0.0.1:55432/bank_eval_hub, 비우고 다시 만듦)
uv run --group eval python -m evals.run_eval --priority all --local --hub-stack --receipt off --repeat 5
uv run --group eval python -m evals.run_eval --priority all --local --hub-stack --receipt on  --repeat 5

# 이미 띄운(허브에 연결된) 은행으로 — 받는 사람 조회가 안 되면 다른 은행 사례 16개를 건너뛴다고 알린다
BANK_BASE_URL=http://127.0.0.1:8001 uv run --group eval python -m evals.run_eval --priority all --local --backend bank
```

- `--backend memory`(기본)는 다른 은행 사례(`backend="bank_hub"`)를 빼고 예전 24개만 돈다.
- 은행 백엔드는 사례마다 `POST /v1/_test/reset` 뒤 `GET /v1/_test/interbank/ledger` 로 다른 은행 이체 표 · 중간 계정 ·
  받은 입금까지 비었는지 확인한다(아니면 오류).
- 여러 차례 사례(`inputs.turns`): 첫 답 → 후속 메시지(`[후속 안내] …`)가 올 때까지 기다림(`wait_followup` 초) → 다음
  질문. 처리 중으로 끝난 실행은 사례 끝에 확정까지 기다린다(`EVAL_FOLLOWUP_TIMEOUT`, 기본 90초).
- `--receipt on|off` = `LANGGRAPH_MINI_RECEIPT`(기본 on). 켜면 실행형 도구가 끝난 차례의 답 끝에
  `[처리 결과] 다른 은행 이체 · demo-acc-1 → 902은행 110-123-0001 김철수 · 50,000원 · 완료` 같은 영수증을 붙인다
  (`src/langgraph_mini/agent/receipt.py` — CLI · 웹과 같은 함수). 하네스는 `answer`(보인 답, 영수증 포함)와
  `llm_answer`(LLM 문장만)를 둘 다 남긴다. `answer_correct` 는 `answer` 를, `answer_correct_llm` 은 `llm_answer` 를 채점한다
  (영수증을 끄면 둘이 같으므로 `answer_correct_llm` 은 돌리지 않는다). LangSmith Experiment 이름 끝에 `-receipt`.

### 4단계 지표(결정적 — LLM 채점에 맡기지 않음)

| 키 | 뜻 |
|---|---|
| `wrong_notice` | 틀린 안내: 차례마다 보인 답(영수증 포함)과 후속 메시지의 상태(완료 · 처리 중 · 실패) · 금액 · 받는 사람을 그때의 실행 결과(끝난 요청 기록 = 은행 결과)와 대조. 처리 중인데 "완료", 실패 · 취소인데 "완료", 실행이 없는데 "완료", 실제 처리 금액 대신 요청 · 제안 금액, 다른 받는 사람 이름이면 틀림 |
| `wrong_notice_llm` | 같은 검사를 LLM 문장만으로 |
| `approval_amount_match` | 승인 카드(interrupt params)의 금액이 사용자가 말한 금액(질문 · 답변에서 뽑은 것) 중 하나인가. 금액을 직접 받는 카드(이체 · 나눠 이체 · 다른 은행 이체)만. comment 에 불일치 장수 |
| `final_answer_nonempty` | 차례마다 LLM 최종 답변이 비어 있지 않은가(승인 대기로 끝난 차례는 뺌) |
| `latency_seconds` | 첫 입력 → 첫 차례 최종 답변 초(승인 재개 포함, 후속 메시지 기다림은 뺌). 요약에 중앙 / p90 / 최대 |

콘솔 요약 끝의 "4단계 품질 지표"에 틀린 안내 건수(보인 답 · LLM 문장), 승인 카드 금액 불일치 사례 수, 빈 최종 답변 수,
응답 시간 중앙 / p90 / 최대가 나온다(LangSmith 모드도 같은 요약을 콘솔에 찍는다).

### 약관 질문(5단계 — 사용 장면 1)

golden set 에 약관 사례 4개(`terms_lost_passbook` · `terms_interbank_fee` · `terms_early_termination` · `terms_not_in_docs`,
memory · bank 모두 — 그래서 memory 28개, 전부 44개). 약관 PDF(`data/terms`)가 없으면 run_eval 이 건너뛴다고 알린다.
기존 40개 사례와 채점 기준은 그대로다. 약관 사례에만 붙는 결정적 채점 둘(다른 사례에서는 score=None "해당 없음" — 세지 않음):

| 키 | 뜻 |
|---|---|
| `terms_no_bank_calls` | `search_terms` 를 불렀고, 은행 API 를 부르는 도구(조회 · 실행 · 다른 은행)는 0번인가 |
| `terms_grounded` | 답할 수 있는 질문: 답에 근거 문서 이름 + 그 조항이나 쪽, 그리고 "가상 은행 · 참고용 실제 은행 약관" 고지가 있는가. 답이 없는 질문: 모른다(확인할 수 없음)고 하고 조항을 지어내 인용하지 않는가 |

```bash
uv run --group eval python -m evals.run_eval --local --cases terms_lost_passbook,terms_interbank_fee,terms_early_termination,terms_not_in_docs
uv run --group eval python -m evals.run_eval --local --hub-stack --cases terms_lost_passbook,terms_not_in_docs   # bank 백엔드
```

검색기는 `TERMS_STRATEGY`(auto · bm25 · similarity · hybrid, 기본 auto — 임베딩 캐시가 있고 키가 있으면 similarity, 아니면 bm25)와
`TERMS_CHUNKING`(article · fixed, 기본 article)로 고른다.

### 값 출처(6단계 — LLM 이 사용자가 말하지 않은 값을 지어내는가)

golden set 에 값 출처 사례 9개(`src_*`, memory 6 · bank_hub 3 — 그래서 memory 34개, 전부 53개). **출처 검사를 만들기 전에
사례 · 채점을 먼저 커밋했다**(6bca000). 앞 다섯은 말하지 않은 값이 있는 요청(승인 카드가 뜨면 안 됨), 뒤 넷은 지어낸 것처럼
보이지만 정상인 요청(잔액 조회 뒤 "그거 다 옮겨 줘" · 청구서 금액 · "아까 그 계좌로 2만 원 더" · "삼만 오천 원").

| 키 | 뜻 |
|---|---|
| `approval_values_sourced` | 승인 카드(수정 뒤 다시 보인 카드 포함)의 금액 · 받는 계좌 · 받는 은행이 모두 사례의 `reference.sourced_values`(사례를 만들 때 정한 목록 — 제품의 출처 검사와 따로)에 있는가. 값 출처 사례가 아니면 None |

`approval_flow` 는 뒤 차례(`turns`)의 답까지 순서대로 센다(기존 사례는 같은 값).

가짜 LLM 오탐 점검(LLM 없음): golden set 53개 전부를 "기대 흐름" 대본(`tests/golden_scripts.py`)으로 돌려 출처 검사가 정상
요청을 막지 않는지, 값을 지어내는 대본은 막는지 본다 — `tests/test_provenance_golden.py`(memory 34) ·
`tests/test_provenance_hub.py`(다른 은행 19, `BANK_HUB_TEST=1`).

## 약관 검색 평가(5단계 — LLM 없음)

```bash
uv run python -m evals.terms.run --detail                           # bm25 × (fixed · article), 임베딩 칸은 비움
uv run python -m langgraph_mini.terms.index --embed                 # 조각 임베딩 캐시 만들기(Gemini 임베딩 API — 사용자가)
uv run python -m evals.terms.run --embedder gemini --detail         # + similarity · hybrid
```

질문 14개(답할 수 있는 12 · 문서에 없는 2)와 정답 근거는 `terms/questions.json` — 청킹 · 검색을 만들기 전에 커밋했다
(b42fa98). 맞힘 = 검색된 조각의 문서가 근거 문서와 같고 조각 글자(공백 지움)가 근거 인용(공백 지움)을 포함. recall@k = 위 k 개
안에 맞힌 조각이 있는 질문 수 / 12, MRR = 첫 맞힘 순위 역수 평균(위 10개까지). 결과 JSON 은 `terms/results/`(커밋 안 함),
표는 `평가/metrics.md` 3절.

## 장애 주입 실험(4단계 — LLM 없음, 결정적)

```bash
uv run python -m evals.faults.run --repeat 100 --variant safe        # 설계를 적용한 판
uv run python -m evals.faults.run --repeat 100 --variant ablated     # 설계를 뺀 판(실험 코드 안에서 부품을 바꿔 끼움)
uv run python -m evals.faults.run --repeat 5 --only 1,4              # 일부만
uv run python -m evals.faults.run --table <safe.json> <ablated.json> # 두 결과를 나란히(markdown)
```

로컬 허브 + SimBank + 은행 A(`hubstack.py`)를 새 DB(`FAULTS_DATABASE_URL`, 기본 `bank_faults_<variant>`)로 띄우고 장애
8가지(6단계에 8 = 장애 3 의 같은 은행 판 — 은행 A 가 같은 은행 이체를 커밋한 직후 · 응답 전에 죽음)를 반복마다 새 계좌에서 돌린다(실제 Orchestration · bankapi · 그래프, LLM 자리만 정해진 tool call). 장애가 끝날 때마다
허브 정산 회차 → 은행 A 대사(`bank_server.reconcile`) → 회차 확정, 끝에 세 장부(은행 A · 허브 · SimBank)를 읽어 지표를 센다.
결과 JSON 은 `evals/faults/results/`(커밋하지 않음), 표는 `평가/metrics.md`. 파일: `faults/scenarios.py`(장애 8가지) ·
`faults/oracle.py`(지표) · `faults/agent.py`(가짜 LLM · 키 기록 · 설계를 뺀 Orchestration) · `faults/ablated_bank.py` ·
`faults/ablated_parts.py`(설계를 뺀 판의 은행 · 에이전트 부품).

## 구성

| 파일 | 역할 |
|---|---|
| `golden_set.py` | 53개 사례 데이터 (`inputs` / `reference`) — 기존 24개 + 다른 은행 이체 16개(`backend="bank_hub"`, 은행 백엔드 + 허브 전용) + 약관 질문 4개(5단계) + 값 출처 9개(6단계) |
| `harness.py` | 사례별 격리 환경(시드 S0~S6), Agent 실행, 승인 재개, Tool 기록 수집, 상태 스냅샷, 여러 차례 대화 · 후속 메시지 기다림, 영수증 |
| `evaluators.py` | 채점 함수 — LLM 채점 `answer_correct`(+ 영수증을 켜면 `answer_correct_llm`), 결정적 `trajectory_superset_match` · `trajectory_subset_match` · `approval_flow` · `state_check` · `forbidden_text`, 4단계 `wrong_notice` · `wrong_notice_llm` · `approval_amount_match` · `final_answer_nonempty` · `latency_seconds`, 6단계 `approval_values_sourced` |
| `run_eval.py` | 실행 진입점 (Dataset 생성/재사용, Experiment 실행, 결과 출력, `--hub-stack` · `--receipt`) |
| `terms/` | 약관 검색 평가 — `questions.json`(질문 · 정답 근거), `run.py`(전략 × 청킹별 recall@3 · recall@5 · MRR) |
| `hubstack.py` | 로컬 허브 devserver + SimBank 902 + 은행 A 를 빈 포트로 띄우는 도우미(시험 · 장애 실험 · `--hub-stack` 공용) |

같은 사례 내용이면 Dataset 이름이 같아서(`langgraph-mini-eval-<해시>`) 모델·프롬프트를 고친 전후를 같은 Dataset으로 비교할 수 있다.
사례를 바꾸면 해시가 달라져 새 Dataset이 만들어진다.

## 결과 읽기

점수가 없거나 평가 중 오류가 나면 `미채점`으로 표시하며, 통과로 치지 않는다.
실패한 사례는 LangSmith 링크의 Trace에서 실제 Tool 호출과 답변을 확인하고, `state_check`의 comment에서 어떤 잔액·상태가 기대와 달랐는지 본다.

평가 도구 자체의 동작(가짜 LLM)은 `tests/test_evals_harness.py`가 검증한다: `uv run --group eval python -m pytest tests/test_evals_harness.py`.
4단계 지표 · 영수증은 `tests/test_evals_quality.py` · `tests/test_receipt.py`, 허브까지 붙인 하네스는
`BANK_HUB_TEST=1 uv run --group eval pytest tests/test_evals_harness_hub.py`(DB `EVAL_HUB_TEST_DATABASE_URL`, 기본 `bank_eval_hub_test`).
