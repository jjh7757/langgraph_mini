"""은행 사용자 토큰(D4) — 은행은 사용자 JWT 로만 부른다(관리자 키 · 공용 서비스 키 없음).

Services 는 프로세스에 하나라 호출마다 requester 를 모른다. 그래서 "지금 누구로 부르는가"를
contextvar 에 둔다 — db/postgres.py 의 current_connection() 과 같은 방식. OrchestrationService 가
query · propose · revise · approve 입구에서 requester_scope(requester_id) 로 걸고(assembly.py),
bankapi 구현체는 current_credentials() 의 값만 쓴다. 값이 없으면 BankCredentialsMissingError
(은행을 부르지 않음).

토큰을 얻는 곳은 BankSessionProvider(requester_id → BankCredentials). 데모 · 시험 · 평가는 시드
사용자 로그인(PasswordLoginSessionProvider + bank/README.md 의 시험용 비밀번호)으로 받고, 만료 전에
다시 받는다. 실제 사용자 로그인 화면은 범위 밖.
"""

import base64
import contextlib
import json
import os
import threading
import time
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Protocol

from .errors import BankCredentialsMissingError

# bank/src/bank_server/seed.py 의 SEED_PASSWORD — 시드 사용자 공통 "시험용" 비밀번호(bank/README.md).
# 실제 서비스 비밀번호가 아니다. 다른 값을 쓰려면 환경 변수 BANK_SEED_PASSWORD.
SEED_TEST_PASSWORD = "demo-pass-1234"


@dataclass(frozen=True)
class BankCredentials:
    user_id: str  # = requester_id = 은행 user_id
    token: str  # 은행 JWT(access_token)

    def __repr__(self) -> str:  # 로그 · 오류 메시지에 토큰이 새지 않게
        return f"BankCredentials(user_id={self.user_id!r}, token=***)"


_current: ContextVar[BankCredentials | None] = ContextVar("_current_bank_credentials", default=None)


@contextlib.contextmanager
def bank_credentials(credentials: BankCredentials) -> Iterator[BankCredentials]:
    """이 블록 안의 은행 호출은 credentials 의 사용자로."""
    token = _current.set(credentials)
    try:
        yield credentials
    finally:
        _current.reset(token)


def current_credentials() -> BankCredentials:
    credentials = _current.get()
    if credentials is None:
        raise BankCredentialsMissingError()
    return credentials


class BankSessionProvider(Protocol):
    def credentials_for(self, requester_id: str) -> BankCredentials: ...


def make_requester_scope(provider: BankSessionProvider) -> Callable[[str], contextlib.AbstractContextManager]:
    """OrchestrationService(requester_scope=...) 에 넘길 함수: requester_id 의 토큰을 받아 contextvar 에 건다."""

    def scope(requester_id: str) -> contextlib.AbstractContextManager:
        return bank_credentials(provider.credentials_for(requester_id))

    return scope


def _jwt_expiry(token: str) -> float | None:
    """서명 검증 없이 exp 만 읽는다(언제 다시 받을지 정하는 용도일 뿐 — 검증은 은행이 한다)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload))["exp"]
        return float(exp)
    except (IndexError, ValueError, KeyError, TypeError):
        return None


class PasswordLoginSessionProvider:
    """POST /v1/users/login(login_id = requester_id)으로 JWT 를 받아 둔다. 만료 refresh_margin 초 전이면
    다시 받는다. exp 를 못 읽으면 fallback_ttl 초마다 다시 받는다."""

    def __init__(
        self,
        login: Callable[[str, str], str],
        password_for: Callable[[str], str],
        *,
        refresh_margin: float = 60.0,
        fallback_ttl: float = 300.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._login = login
        self._password_for = password_for
        self._refresh_margin = refresh_margin
        self._fallback_ttl = fallback_ttl
        self._clock = clock
        self._cache: dict[str, tuple[BankCredentials, float]] = {}
        self._lock = threading.Lock()

    def credentials_for(self, requester_id: str) -> BankCredentials:
        with self._lock:
            cached = self._cache.get(requester_id)
            now = self._clock()
            if cached is not None and now < cached[1] - self._refresh_margin:
                return cached[0]
            token = self._login(requester_id, self._password_for(requester_id))
            expiry = _jwt_expiry(token) or (now + self._fallback_ttl + self._refresh_margin)
            credentials = BankCredentials(user_id=requester_id, token=token)
            self._cache[requester_id] = (credentials, expiry)
            return credentials

    def invalidate(self, requester_id: str) -> None:
        with self._lock:
            self._cache.pop(requester_id, None)


def seed_password_for(requester_id: str) -> str:
    """데모 · 시험 · 평가용: 시드 사용자는 모두 같은 시험용 비밀번호."""
    return os.environ.get("BANK_SEED_PASSWORD", SEED_TEST_PASSWORD)
