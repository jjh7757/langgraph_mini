"""bankapi 전용 예외. 은행 오류 중 기존 도메인 예외로 되돌릴 수 없는 것만 여기로 온다
(대응표는 mapping.py 의 ERROR_CODE_EXCEPTIONS)."""


from ..orchestration.domain import OutcomeUnknownError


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


# 은행이 이유를 밝힌 5xx — 돈을 움직이기 전에 멈췄다는 뜻(수취 조회 단계 · 설정 없음)이라 "결과 모름"이 아니다.
NOT_EXECUTED_5XX = {"HUB_UNAVAILABLE", "RECEIVER_UNAVAILABLE", "HUB_REJECTED", "INTERBANK_NOT_CONFIGURED"}


def is_outcome_unknown(exc: BankApiError) -> bool:
    """실행형 호출을 보냈는데 결과를 모름: 연결 끊김 · 타임아웃(BANK_UNAVAILABLE), 재시도 끝까지 이유 없는 5xx, 또는 같은
    키의 첫 요청을 은행이 아직 처리 중(409 IDEMPOTENCY_KEY_IN_PROGRESS — 재시도가 첫 요청을 앞지름). 은행이 출금을 커밋한
    뒤 죽었을 수도 있으므로 실패로 단정하지 않는다(D2)."""
    if exc.code in ("BANK_UNAVAILABLE", "IDEMPOTENCY_KEY_IN_PROGRESS"):
        return True
    return (exc.status_code or 0) >= 500 and exc.code not in NOT_EXECUTED_5XX


class BankOutcomeUnknownError(BankApiError, OutcomeUnknownError):
    """실행형 은행 호출의 결과를 모름(6단계) — BankClient.execute 가 낸다. Orchestration 은 처리 중으로 두고 같은 키로
    다시 묻는다(OutcomeUnknownError). BankApiError 이기도 해서 예전처럼 잡는 곳(다른 은행 이체)도 그대로 돈다."""
