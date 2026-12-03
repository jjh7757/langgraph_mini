"""bankapi 클라이언트 · 매핑 · 세션 — 은행 서버 없이 httpx.MockTransport 로(항상 돈다).

실제 은행 서버로 도는 결정적 시험은 tests/test_bank_backend.py(BANK_TEST_SERVER 가 있을 때만).
"""

import base64
import json

import httpx
import pytest

from langgraph_mini.account.domain import (
    AccountNotFoundError,
    DuplicateNicknameError,
    InsufficientBalanceError,
)
from langgraph_mini.account.services.transfer import AccountSelfTransferError, StaleConditionalTransferError
from langgraph_mini.bankapi.assembly import assemble_bank_orchestration
from langgraph_mini.bankapi.client import BankClient
from langgraph_mini.bankapi.errors import BankApiError, BankCredentialsMissingError
from langgraph_mini.bankapi.services import BankAccountQueryService, BankAccountTransferService
from langgraph_mini.bankapi.session import (
    BankCredentials,
    PasswordLoginSessionProvider,
    bank_credentials,
    current_credentials,
)
from langgraph_mini.billing.domain import BillAlreadyPaidError, BillNotFoundError
from langgraph_mini.card.domain import (
    CardAlreadyLostError,
    CardNotFoundError,
    CardNotLockedError,
    CardNotLostError,
    CardNotUsableError,
    ReissueRequestAlreadyExistsError,
    ReissueRequestNotFoundError,
    ReissueRequestNotModifiableError,
)
from langgraph_mini.orchestration.call_context import bind_request_id
from langgraph_mini.orchestration.completed_repository import MemoryCompletedRequestRepository
from langgraph_mini.orchestration.domain import IdempotencyConflictError, NotOwnerError
from langgraph_mini.orchestration.pending_repository import MemoryPendingRepository

CREDS = BankCredentials(user_id="demo-user", token="tok-demo")


class Recorder:
    """보낸 요청을 기록하고, 정해 둔 응답(또는 예외)을 차례로 돌려주는 가짜 전송층."""

    def __init__(self, *responses):
        self.requests: list[httpx.Request] = []
        self._responses = list(responses)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        item = self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
        if isinstance(item, Exception):
            raise item
        return item


def _ok(data, status=200):
    return httpx.Response(status, json={"data": data, "message": None})


def _err(status, code, message="m"):
    return httpx.Response(status, json={"error": {"code": code, "message": message, "details": []}})


def _client(recorder, **kwargs):
    return BankClient("http://bank.test", transport=httpx.MockTransport(recorder), sleep=lambda s: None, **kwargs)


TRANSFER_DATA = {
    "transfer_id": "t-1",
    "from_account_id": "demo-acc-1",
    "to_account_id": "demo-acc-2",
    "amount": 1000,
    "status": "COMPLETED",
    "from_balance_after": 499000,
    "created_at": "2026-12-03T01:00:00+00:00",
}


# ── 토큰 · 멱등 키가 없으면 보내지 않는다 ─────────────────────────────────


def test_call_without_credentials_fails_before_sending():
    recorder = Recorder(_ok({"accounts": [], "total_balance": 0}))
    service = BankAccountQueryService(_client(recorder))

    with pytest.raises(BankCredentialsMissingError):
        service.get_accounts("demo-user")
    with pytest.raises(BankCredentialsMissingError):
        current_credentials()
    assert recorder.requests == []


def test_execute_outside_approved_request_has_no_key_and_is_not_sent():
    recorder = Recorder(_ok(TRANSFER_DATA, 201))
    service = BankAccountTransferService(_client(recorder))

    with bank_credentials(CREDS), pytest.raises(BankApiError) as info:
        service.transfer("demo-acc-1", "demo-acc-2", 1000)
    assert info.value.code == "IDEMPOTENCY_KEY_MISSING"
    assert recorder.requests == []


def test_execute_sends_token_and_request_id_as_idempotency_key():
    recorder = Recorder(_ok(TRANSFER_DATA, 201))
    service = BankAccountTransferService(_client(recorder))

    with bank_credentials(CREDS), bind_request_id("call-123"):
        transactions = service.transfer("demo-acc-1", "demo-acc-2", 1000)

    (request,) = recorder.requests
    assert request.headers["Authorization"] == "Bearer tok-demo"
    assert request.headers["Idempotency-Key"] == "call-123"
    assert json.loads(request.content) == {
        "from_account_id": "demo-acc-1",
        "to_account_id": "demo-acc-2",
        "amount": 1000,
    }
    assert [(t.account_id, t.transaction_type.name, t.amount, t.counterpart_id) for t in transactions] == [
        ("demo-acc-1", "TRANSFER_OUT", 1000, "demo-acc-2"),
        ("demo-acc-2", "TRANSFER_IN", 1000, "demo-acc-1"),
    ]
    assert transactions[0].created_at.tzinfo is None and transactions[0].created_at.hour == 10  # KST


def test_get_sends_no_idempotency_key():
    recorder = Recorder(_ok({"accounts": [], "total_balance": 0}))
    with bank_credentials(CREDS), bind_request_id("call-123"):
        BankAccountQueryService(_client(recorder)).get_total_balance("demo-user")
    assert "Idempotency-Key" not in recorder.requests[0].headers


def test_owner_scoped_query_refuses_other_owner_id_without_calling_bank():
    recorder = Recorder(_ok({"accounts": [], "total_balance": 0}))
    with bank_credentials(CREDS), pytest.raises(NotOwnerError):
        BankAccountQueryService(_client(recorder)).get_accounts("demo-user-2")
    assert recorder.requests == []


# ── 재시도: 같은 키로, 4xx 는 다시 보내지 않음 ────────────────────────────


def test_dropped_response_is_resent_with_same_key():
    recorder = Recorder(httpx.ReadError("끊김"), _ok(TRANSFER_DATA, 201))
    with bank_credentials(CREDS), bind_request_id("call-1"):
        BankAccountTransferService(_client(recorder)).transfer("demo-acc-1", "demo-acc-2", 1000)

    assert [r.headers["Idempotency-Key"] for r in recorder.requests] == ["call-1", "call-1"]


def test_5xx_is_retried_three_times_then_bank_api_error():
    recorder = Recorder(_err(500, "INTERNAL_SERVER_ERROR"))
    with bank_credentials(CREDS), bind_request_id("call-1"), pytest.raises(BankApiError) as info:
        BankAccountTransferService(_client(recorder)).transfer("demo-acc-1", "demo-acc-2", 1000)

    assert info.value.code == "INTERNAL_SERVER_ERROR"
    assert len(recorder.requests) == 4  # 처음 1 + 다시 3
    assert {r.headers["Idempotency-Key"] for r in recorder.requests} == {"call-1"}


def test_timeout_every_time_becomes_bank_unavailable():
    recorder = Recorder(httpx.ReadTimeout("느림"))
    with bank_credentials(CREDS), bind_request_id("call-1"), pytest.raises(BankApiError) as info:
        BankAccountTransferService(_client(recorder)).transfer("demo-acc-1", "demo-acc-2", 1000)
    assert info.value.code == "BANK_UNAVAILABLE"
    assert len(recorder.requests) == 4


def test_4xx_is_not_retried():
    recorder = Recorder(_err(400, "INSUFFICIENT_BALANCE"))
    with bank_credentials(CREDS), bind_request_id("call-1"), pytest.raises(InsufficientBalanceError):
        BankAccountTransferService(_client(recorder)).transfer("demo-acc-1", "demo-acc-2", 10**9)
    assert len(recorder.requests) == 1


# ── 오류 코드 → 기존 도메인 예외 ────────────────────────────────────────


@pytest.mark.parametrize(
    ("status", "code", "expected"),
    [
        (404, "ACCOUNT_NOT_FOUND", AccountNotFoundError),
        (403, "ACCOUNT_FORBIDDEN", NotOwnerError),
        (400, "INSUFFICIENT_BALANCE", InsufficientBalanceError),
        (409, "DUPLICATE_NICKNAME", DuplicateNicknameError),
        (400, "SELF_TRANSFER_NOT_ALLOWED", AccountSelfTransferError),
        (409, "BALANCE_CHANGED", StaleConditionalTransferError),
        (404, "CARD_NOT_FOUND", CardNotFoundError),
        (403, "CARD_FORBIDDEN", NotOwnerError),
        (409, "CARD_NOT_USABLE", CardNotUsableError),
        (409, "CARD_NOT_LOCKED", CardNotLockedError),
        (409, "CARD_ALREADY_LOST", CardAlreadyLostError),
        (409, "CARD_NOT_LOST", CardNotLostError),
        (404, "REISSUE_REQUEST_NOT_FOUND", ReissueRequestNotFoundError),
        (403, "REISSUE_REQUEST_FORBIDDEN", NotOwnerError),
        (409, "REISSUE_REQUEST_ALREADY_EXISTS", ReissueRequestAlreadyExistsError),
        (409, "REISSUE_REQUEST_NOT_MODIFIABLE", ReissueRequestNotModifiableError),
        (404, "BILL_NOT_FOUND", BillNotFoundError),
        (403, "BILL_FORBIDDEN", NotOwnerError),
        (409, "BILL_ALREADY_PAID", BillAlreadyPaidError),
        (409, "IDEMPOTENCY_KEY_REUSED", IdempotencyConflictError),
        (422, "VALIDATION_ERROR", ValueError),
        (403, "SOMETHING_NEW_FORBIDDEN", NotOwnerError),
    ],
)
def test_error_codes_map_to_domain_exceptions(status, code, expected):
    recorder = Recorder(_err(status, code, "은행 메시지"))
    with bank_credentials(CREDS), pytest.raises(expected) as info:
        BankAccountQueryService(_client(recorder)).get_account("demo-acc-1")
    assert type(info.value) is expected
    assert str(info.value) == "은행 메시지"


@pytest.mark.parametrize("code", ["DAILY_LIMIT_EXCEEDED", "PER_TRANSFER_LIMIT_EXCEEDED", "INVALID_TOKEN"])
def test_unmapped_codes_become_bank_api_error(code):
    recorder = Recorder(_err(401 if code == "INVALID_TOKEN" else 400, code))
    with bank_credentials(CREDS), pytest.raises(BankApiError) as info:
        BankAccountQueryService(_client(recorder)).get_account("demo-acc-1")
    assert info.value.code == code


# ── 세션 provider · Orchestration 의 요청자 범위 ─────────────────────────


def _jwt(exp: int) -> str:
    def part(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'HS256'})}.{part({'sub': 'demo-user', 'exp': exp})}.sig"


def test_session_provider_caches_until_near_expiry():
    now = [1_000.0]
    logins = []

    def login(login_id, password):
        logins.append((login_id, password))
        return _jwt(int(now[0]) + 3600)

    provider = PasswordLoginSessionProvider(login, lambda uid: "pw", clock=lambda: now[0])
    first = provider.credentials_for("demo-user")
    assert provider.credentials_for("demo-user") is first
    now[0] += 3600 - 59  # 만료 60초 전 안쪽 → 다시 받음
    provider.credentials_for("demo-user")
    assert logins == [("demo-user", "pw"), ("demo-user", "pw")]
    assert first.token not in repr(first)


def test_orchestration_binds_each_requester_token_for_queries_and_ownership():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers.get("Authorization")))
        if request.url.path == "/v1/accounts/demo-acc-3":
            return _err(403, "ACCOUNT_FORBIDDEN", "본인 계좌가 아닙니다: demo-acc-3")
        return _ok({"accounts": [], "total_balance": 0})

    class Provider:
        def credentials_for(self, requester_id):
            return BankCredentials(user_id=requester_id, token=f"tok-{requester_id}")

    client = BankClient("http://bank.test", transport=httpx.MockTransport(handler))
    orchestration = assemble_bank_orchestration(
        client=client,
        session_provider=Provider(),
        pending_repo=MemoryPendingRepository(),
        completed_repo=MemoryCompletedRequestRepository(),
    )

    assert orchestration.query("account.get_total_balance", {"owner_id": "demo-user"}, "demo-user") == 0
    with pytest.raises(NotOwnerError):
        orchestration.propose(
            "account.transfer", {"from_id": "demo-acc-3", "to_id": "demo-acc-1", "amount": 1}, "demo-user-2", "t", "r"
        )
    assert seen == [
        ("/v1/accounts", "Bearer tok-demo-user"),
        ("/v1/accounts/demo-acc-3", "Bearer tok-demo-user-2"),
    ]
    with pytest.raises(BankCredentialsMissingError):  # 범위 밖에는 남지 않는다
        current_credentials()


# ── 백엔드 선택(환경 변수) ──────────────────────────────────────────────


def test_backend_env_selection(monkeypatch):
    from langgraph_mini.agent.wiring import bank_base_url_from_env

    monkeypatch.delenv("LANGGRAPH_MINI_BACKEND", raising=False)
    monkeypatch.delenv("BANK_BASE_URL", raising=False)
    assert bank_base_url_from_env() is None  # 기본값: 지금처럼 JSON · SQL
    monkeypatch.setenv("LANGGRAPH_MINI_BACKEND", "bank")
    with pytest.raises(ValueError):
        bank_base_url_from_env()
    monkeypatch.setenv("BANK_BASE_URL", "http://127.0.0.1:8001")
    assert bank_base_url_from_env() == "http://127.0.0.1:8001"
    monkeypatch.setenv("LANGGRAPH_MINI_BACKEND", "nope")
    with pytest.raises(ValueError):
        bank_base_url_from_env()
