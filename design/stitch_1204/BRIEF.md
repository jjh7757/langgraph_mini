# 화면 다시 그리기 지시서 — Stitch 시안 반영(12-04)

사용자 지시: "우리 front 화면을 Stitch 에서 만들어 봐" → 기능 목록만 주고 Stitch(Google)가 디자인한 시안 3장 → "반영해 줘".

## 참고(이 폴더)
- `home_ai_chat.html` · `home_ai_chat.png` — 홈: 위 메뉴 + 왼쪽 업무 영역(총자산 · 계좌 카드 · 거래내역 표와 필터 · 카드 관리 · 미납 청구서) + 오른쪽에 붙은 AI 상담 패널(승인 카드 · 약관 출처 답)
- `transfer_approval.html` · `transfer_approval.png` — 이체: 즉시 / 조건부 / 분할 / 타행 탭, 수취인 조회 결과, 조건부 계산 미리보기, 처리 중 현황 + 오른쪽 AI 패널
- `ops_trace.html` · `ops_trace.png` — 운영자 추적: 왼쪽 최근 요청 목록, 오른쪽 단계별 칸(대화의 말 → 승인 카드 → 실행 결과 → 은행 거래 · 상태 변화 → 은행 간 중계 기록)
- 시안은 Tailwind CDN + Google Fonts(Material Symbols) 로 되어 있다. 색 · 글꼴 · 모서리 · 그림자 값은 각 파일 `tailwind.config` 의 theme 에 있다.
- 시안의 숫자 · 이름 · 은행(18,450,500원, 김민수, 국민은행 등)은 Stitch 가 지어낸 예시다. **화면에 그대로 넣지 말 것.**

## 바꿀 파일
- `src/langgraph_mini/api/static/chat.html`(고객 웹, 지금 약 2,050줄 — 대시보드 · 계좌 · 거래내역 · 카드 · 청구서 · 이체 단계 화면 · 채팅 패널이 한 파일)
- `src/langgraph_mini/api/static/ops.html`(운영자 추적, 약 90줄)

## 요구
1. **시안의 시각 언어와 배치를 따른다**: 색 · 글꼴 크기 · 간격 · 카드 · 표 · 배지 · 버튼 꼴을 시안의 theme 에서 가져와 CSS 변수로. 넓은 화면은 "위 메뉴 + 왼쪽 업무 영역 + 오른쪽에 붙은 AI 상담 패널"(시안처럼 늘 보임). 좁은 화면(모바일)은 지금처럼 업무 화면 + 떠 있는 채팅 버튼 → 패널.
2. **바깥 런타임 의존 없음**: Tailwind CDN · Google Fonts · Material Symbols 를 페이지에 넣지 말 것. 손으로 쓴 CSS 와 인라인 SVG(또는 글자) 아이콘으로. 글꼴은 지금 쓰는 것을 그대로(지금 파일이 어떻게 불러오는지 보고 유지).
3. **진짜 데이터 · 진짜 기능만**: 화면의 모든 숫자 · 이름은 지금처럼 API(`/api/accounts` · `/api/accounts/{id}/transactions` · `/api/cards` · `/api/bills` · `/api/transfer` · 카드 · 청구서 POST · `/api/session` · `/api/chat/{thread}` · `/api/threads/{thread}/followups`)에서. 웹 API 가 없는 기능(조건부 · 분할 · 다른 은행 이체, 재발급 배송지 변경 등)은 가짜 입력 폼을 만들지 말고, 그 탭에서 하는 일을 설명하고 **AI 상담 패널에 예시 요청을 채워 넣는 버튼**("AI 상담으로 하기")으로 잇는다 — 실행은 늘 채팅의 승인 카드를 거친다. 시안의 "타행 지연 처리 현황" 같은 목록도 데이터가 없으면 만들지 않는다.
4. **지금 동작을 하나도 잃지 않는다**: 승인 카드(글자 그대로 `textContent`, 승인 · 거절 · 다시 말할게요), 답의 마크다운(`renderMarkdown` — HTML 이스케이프 먼저, md-begin ~ md-end 구간 그대로 두거나 같은 동작), 받는 사람 목록 501 조용히 넘김, 후속 메시지 폴링, 세션 만들기, 영수증 줄, 화면(REST) 이체 · 카드 · 청구서 흐름과 결과 모름 503 안내, 잔액 새로 고침. 시안에 있는 승인 카드의 "무엇을 · 어디서 → 어디로 · 얼마" 칸 꼴은 서버가 주는 한 줄 요약 문장을 그대로 보이는 것으로 충분하다(서버 응답 꼴을 바꾸지 말 것).
5. **운영자 추적(ops.html)**: 시안처럼 왼쪽 최근 요청 목록(상태 배지), 오른쪽 단계별 칸. 데이터는 지금 쓰는 `/ops/api/requests` · `/ops/api/trace/{id}` 응답 그대로 — 지금 화면이 보이는 내용(추적 ID 묶음, 이 요청의 차례 / 접힌 다른 말, 승인 카드 params · 해시 · 시각 · 답한 말, 결과, 은행 A 원문, 허브 원문)을 모두 보이고, 원문 JSON 은 접을 수 있게. 토큰 입력 · 저장 방식은 그대로. 모든 글은 `textContent` 로(서버 · 사용자 글을 HTML 로 해석하지 않음).
6. 접근성: 버튼은 `<button>`, 색만으로 상태를 나타내지 말고 글자도(완료 · 처리 중 · 실패).

## 확인
- `tests/test_screens.py` 와 화면 배선 시험이 통과해야 한다. 시험이 옛 마크업 문자열에 기대 실패하면 그 시험이 지키려던 것(예: 승인 카드는 textContent, 501 은 알림 없음)이 새 코드에서도 지켜지는지 보고 시험을 새 구조에 맞춰 고친다 — 단언을 약하게 하지 말 것.
- `renderMarkdown` node 시험 통과.
- 루트 `uv run pytest -q -p no:cacheprovider` 와 `BANK_TEST_SERVER=1 BANK_HUB_TEST=1 ... uv run --group eval pytest -q -p no:cacheprovider`(DB 변수 넷 BANK_TEST · BANK_HUB_TEST · EVAL_HUB_TEST · PROVENANCE_HUB_TEST `_DATABASE_URL` 을 모두 `_ui7` 이름으로) 전부 통과.
- 가능하면 headless Chrome 으로 정적 렌더를 찍어 시안과 견줘 본다(실제 데이터 화면 확인은 검토자가 compose 로 한다).

## 하지 말 것
- push · 이력 다시 쓰기 · 배포. Docker · PG 5432 · 포트 8000 · 18080(검토자의 compose) 건드리기. `.env` 읽기 · 출력. ` D .env.example` 되살리기.
- LLM · 임베딩 API 호출. 서버(파이썬) 응답 꼴 바꾸기(화면 때문에 꼭 필요하면 먼저 보고).
- 시안의 예시 숫자 · 이름 넣기, 없는 기능을 있는 것처럼 보이는 화면.

## 끝낼 때
- 논리 단위 커밋(한국어, 제목 · 빈 줄 · 본문, 끝에 빈 줄 + `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`).
- 보고: 커밋 목록, 화면별로 시안에서 가져온 것 · 바꾼 것 · 뺀 것(이유), 없는 기능을 잇는 방식, 고친 시험과 이유, 시험 결과 줄, 검토자가 compose 에서 볼 곳.
