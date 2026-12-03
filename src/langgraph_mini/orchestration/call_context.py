"""Orchestration 이 실행 중인 "현재 요청"을 도메인 서비스 구현체에 알리는 contextvar.

Services 는 프로세스에 하나라 메서드 인자로는 request_id 를 모른다. 은행 API 구현체(bankapi)는
실행형 호출의 Idempotency-Key 를 이 값으로 만든다 — db/postgres.py 의 current_connection() 과
같은 방식. 메모리 · JSON · SQL 구현체는 이 값을 쓰지 않는다.

한 요청이 은행 호출 여러 번으로 나뉘면 next_idempotency_key() 가 "{request_id}", "{request_id}:1",
"{request_id}:2" … 처럼 결정적으로 만든다(같은 approve 를 다시 실행해도 같은 순서 · 같은 키).
"""

import contextlib
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass
class _RequestScope:
    request_id: str
    calls: int = 0


_current: ContextVar[_RequestScope | None] = ContextVar("_current_request_scope", default=None)


@contextlib.contextmanager
def bind_request_id(request_id: str):
    token = _current.set(_RequestScope(request_id))
    try:
        yield
    finally:
        _current.reset(token)


def current_request_id() -> str | None:
    scope = _current.get()
    return None if scope is None else scope.request_id


def next_idempotency_key() -> str | None:
    """이번 요청의 다음 실행형 호출에 쓸 키. 요청 밖(approve 밖)이면 None."""
    scope = _current.get()
    if scope is None:
        return None
    key = scope.request_id if scope.calls == 0 else f"{scope.request_id}:{scope.calls}"
    scope.calls += 1
    return key
