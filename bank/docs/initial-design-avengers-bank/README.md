# 초기 설계 — AvengersBank(2026-11-04)

이 폴더는 은행 서버의 첫 설계 문서다. 원래 저장소 <https://github.com/jjh7757/avengers-bank> main 의
커밋 076952c 에서 옮겼다(그 저장소의 `feature/backend-api` 브랜치에는 따로 키운 전체 구현이 있다 — 이 폴더와 무관). 본인이 혼자 만든 뼈대(계층 구조 router → service → repository, 공통 응답 · 오류 코드 규칙, ERD, API 목록)이고,
`bank/` 의 구현이 이 구조를 따라 계좌 · 이체 · 카드 · 청구서 · 다른 은행 이체를 채웠다.

- `ERD.md` · `API_ENDPOINTS.md` · `PROJECT_STRUCTURE.md` · `AvengersBankDiagram.drawio` — 원문 그대로(문서 안의 "팀" 표현은
  당시 나눠 맡을 계획을 적은 것).
- 지금 동작과 다른 곳은 `bank/README.md` 가 기준이다.
