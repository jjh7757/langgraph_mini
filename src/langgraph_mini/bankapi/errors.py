"""bankapi 전용 예외. 은행 오류 중 기존 도메인 예외로 되돌릴 수 없는 것만 여기로 온다
(대응표는 mapping.py 의 ERROR_CODE_EXCEPTIONS)."""


class BankApiError(Exception):
    """기존 도메인 예외에 대응이 없는 은행 오류(한도 초과 · 인증 실패 · 서버 오류 · 연결 실패 등).

    code: 은행 오류 코드(예: DAILY_LIMIT_EXCEEDED) 또는 이 클라이언트가 붙인 코드
          (BANK_UNAVAILABLE · IDEMPOTENCY_KEY_MISSING · UNSUPPORTED · CREDENTIALS_MISSING).
    """

    def __init__(self, code: str, message: str, status_code: int | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.status_code = status_code


class BankCredentialsMissingError(BankApiError):
    """현재 컨텍스트에 은행 사용자 토큰이 없음 — 은행을 부르지 않고 바로 실패한다
    (조용히 다른 사람으로 부르지 않음)."""

    def __init__(self) -> None:
        super().__init__(
            "CREDENTIALS_MISSING",
            "은행 사용자 토큰이 없습니다 — bank_credentials(...) 범위 안에서만 은행 API 를 부를 수 있습니다.",
        )
