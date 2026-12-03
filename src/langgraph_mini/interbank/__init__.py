"""다른 은행 이체(3단계 — 허브 경유). 에이전트 쪽 도메인 값 · 예외 · 서비스 Protocol.

실제 구현은 은행 백엔드(bankapi/services.py 의 BankInterbankService — 은행 A 의 /v1/interbank/* 를 부른다).
메모리 · JSON · SQL 백엔드는 UnsupportedInterbankService(모두 InterbankNotSupportedError — "지원 안 함").
허브는 에이전트가 직접 부르지 않는다(ClearingHub SPEC 6절: 돈이 움직이는 호출은 은행 서비스 안에서만).
"""
