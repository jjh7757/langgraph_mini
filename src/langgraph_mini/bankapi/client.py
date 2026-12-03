"""은행 HTTP API 동기 클라이언트(httpx — 에이전트 코드가 동기다).

- 모든 업무 호출은 현재 컨텍스트의 사용자 JWT 로(session.current_credentials). 없으면 보내기 전에 실패.
- 실행형 호출(POST · PATCH)의 Idempotency-Key = Orchestration 의 request_id
  (orchestration/call_context.next_idempotency_key — 한 요청에 호출이 여럿이면 "{request_id}:{순번}").
  키가 없으면(approve 밖) 보내지 않는다. 무작위 키는 만들지 않는다(D1).
- 네트워크 오류 · 타임아웃 · 5xx 는 **같은 키로** 최대 max_retries 번 다시 보낸다(짧은 대기). 은행이 같은
  키의 처음 결과를 돌려주므로 두 번 실행되지 않는다. 4xx 는 다시 보내지 않는다. 조회(GET)는 키 없이.
- 실패 응답은 mapping.exception_for 로 기존 도메인 예외(또는 BankApiError)로 바꿔 던진다.
- 실행형 호출을 보냈는데 결과를 모르면(재시도 끝까지 연결 끊김 · 이유 없는 5xx, 같은 키 처리 중) BankOutcomeUnknownError
  (6단계 — Orchestration 이 처리 중으로 두고 같은 키로 다시 물어 확정. 같은 은행 이체 · 납부 · 카드 등 모든 실행형).
"""

import time
from collections.abc import Callable
from typing import Any

import httpx

from ..orchestration.call_context import next_idempotency_key
from .errors import BankApiError, BankOutcomeUnknownError, is_outcome_unknown
from .mapping import exception_for
from .session import current_credentials

DEFAULT_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
_RETRYABLE_TRANSPORT_ERRORS = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)


class BankClient:
    def __init__(
        self,
        base_url: str,
        *,
        timeout: httpx.Timeout | float = DEFAULT_TIMEOUT,
        transport: httpx.BaseTransport | None = None,
        max_retries: int = 3,
        retry_backoff: float = 0.2,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._http = httpx.Client(base_url=self.base_url, timeout=timeout, transport=transport)
        self._max_retries = max_retries
        self._retry_backoff = retry_backoff
        self._sleep = sleep

    def close(self) -> None:
        self._http.close()

    # ── 인증 ──
    def login(self, login_id: str, password: str) -> str:
        """POST /v1/users/login → access_token. 토큰 없이 부르는 유일한 호출."""
        response = self._send("POST", "/v1/users/login", json={"login_id": login_id, "password": password})
        return self._data(response)["access_token"]

    # ── 업무 ──
    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        credentials = current_credentials()
        response = self._send("GET", path, params=params, headers=_auth(credentials.token))
        return self._data(response)

    def query_post(self, path: str, json: dict[str, Any]) -> Any:
        """상태를 바꾸지 않는 POST 조회(다른 은행 받는 사람 조회 /v1/interbank/inquiry). 멱등 키 없이, 토큰만."""
        credentials = current_credentials()
        response = self._send("POST", path, json=json, headers=_auth(credentials.token))
        return self._data(response)

    def execute(
        self,
        method: str,
        path: str,
        json: dict[str, Any] | None = None,
        *,
        timeout: httpx.Timeout | float | None = None,
    ) -> Any:
        """상태를 바꾸는 호출(POST · PATCH). 토큰 · 멱등 키를 먼저 확인하고 보낸다.
        timeout: 이 호출만 길게(다른 은행 이체는 은행이 허브를 부른 뒤 답한다). 생략하면 클라이언트 기본값."""
        credentials = current_credentials()
        key = next_idempotency_key()
        if key is None:
            raise BankApiError(
                "IDEMPOTENCY_KEY_MISSING",
                "실행형 은행 호출은 승인된 요청(OrchestrationService.approve) 안에서만 보낼 수 있습니다.",
            )
        headers = {**_auth(credentials.token), "Idempotency-Key": key}
        extra = {} if timeout is None else {"timeout": timeout}
        try:
            response = self._send(method, path, json=json, headers=headers, **extra)
            return self._data(response)
        except BankApiError as exc:
            # 6단계: 보냈는데 결과를 모르면(연결 끊김 · 이유 없는 5xx · 같은 키 처리 중) 실패가 아니라 "결과 모름" —
            # Orchestration 이 처리 중으로 두고 같은 키로 다시 묻는다. 모든 실행형 호출이 이 한 곳을 지난다.
            if isinstance(exc, BankOutcomeUnknownError) or not is_outcome_unknown(exc):
                raise
            raise BankOutcomeUnknownError(exc.code, exc.message, exc.status_code) from exc

    # ── 내부 ──
    def _send(self, method: str, path: str, **kwargs) -> httpx.Response:
        """보내고, 연결 오류 · 타임아웃 · 5xx 면 같은 요청(같은 헤더 = 같은 멱등 키)을 다시 보낸다."""
        attempt = 0
        while True:
            try:
                response = self._http.request(method, path, **kwargs)
            except _RETRYABLE_TRANSPORT_ERRORS as exc:
                if attempt >= self._max_retries:
                    raise BankApiError(
                        "BANK_UNAVAILABLE", f"은행 서버에 연결하지 못했습니다({type(exc).__name__})."
                    ) from exc
            else:
                if response.status_code < 500 or attempt >= self._max_retries:
                    return response
            attempt += 1
            self._sleep(self._retry_backoff * attempt)

    @staticmethod
    def _data(response: httpx.Response) -> Any:
        if response.is_success:
            return response.json()["data"]
        code, message = "HTTP_ERROR", response.text[:200]
        try:
            error = response.json()["error"]
            code, message = error["code"], error["message"]
        except (ValueError, KeyError, TypeError):
            pass
        raise exception_for(response.status_code, code, message)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}
