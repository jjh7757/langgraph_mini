"""은행 A 서버(bank/) HTTP API 로 Services · 소유권 조회 저장소를 채우는 구현체.

에이전트의 도메인 코드(account · card · billing 의 Default*Service) 대신 은행이 한 트랜잭션 · 잠금 ·
한도 검사로 조회 · 실행한다. 대화 · 승인 · 복구 흐름(orchestration, agent)은 그대로 쓰고, 이 패키지는
Services Protocol 과 ownership 이 쓰는 Repos 자리만 바꿔 끼운다(bankapi/assembly.py).

    session.py   사용자 JWT(contextvar) · BankSessionProvider(requester_id → JWT)
    client.py    httpx 동기 클라이언트 — 토큰 · Idempotency-Key · 재시도 · 오류 → 도메인 예외
    mapping.py   영문 API 값 ↔ 한국어 도메인 값, 응답 → 도메인 객체, 오류 코드 → 도메인 예외
    services.py  Services Protocol 8개 구현
    repos.py     소유권 사전 검사용 읽기 전용 저장소 어댑터
    assembly.py  OrchestrationService 조립
"""
