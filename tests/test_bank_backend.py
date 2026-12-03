"""은행 백엔드 결정적 시험(LLM 없음) — 실제로 띄운 은행 서버(bank/)에 Orchestration 을 직접 부른다.

BANK_TEST_SERVER 가 없으면 전부 건너뛴다(tests/conftest.py 의 bank_server_url 픽스처).

1) 통합 전(메모리) · 통합 후(은행)를 같은 시드 · 같은 호출로 나란히 돌려 결과(성공 여부 · error_type ·
   반환값)와 상태(잔액 · 카드 · 청구서 · 재발급)가 같은지 본다 — README 의 S1~S7 · F1~F7 과 같은 장면 + 그 밖.
2) D1 멱등 키 · D3 승인 내용 해시 · D4 사용자 토큰을 은행에 대고 확인한다.
"""

import copy

import httpx
import pytest

from evals.harness import (
    DEMO_OWNER_ID,
    _bank_client,
    build_bank_env,
    build_env,
    snapshot,
)
from langgraph_mini.account.domain import TransactionFilter, TransactionType, TransferCondition
from langgraph_mini.agent.propose_tools import _to_plain
from langgraph_mini.bankapi.assembly import assemble_bank_orchestration, build_bank_services
from langgraph_mini.bankapi.client import BankClient
from langgraph_mini.bankapi.errors import BankCredentialsMissingError
from langgraph_mini.bankapi.session import bank_credentials
from langgraph_mini.card.domain import DeliveryAddress
from langgraph_mini.orchestration.call_context import bind_request_id
from langgraph_mini.orchestration.completed_repository import MemoryCompletedRequestRepository
from langgraph_mini.orchestration.domain import (
    IdempotencyConflictError,
    NotOwnerError,
    PendingRequestNotPendingError,
    PendingStatus,
)
from langgraph_mini.orchestration.pending_repository import MemoryPendingRepository

U = DEMO_OWNER_ID
U2 = "demo-user-2"
ACC1, ACC2, ACC3, ACC5 = "demo-acc-1", "demo-acc-2", "demo-acc-3", "demo-acc-5"
CARD, BILL = "demo-card-1", "demo-bill-1"


# ── 같은 장면을 두 백엔드에 ──────────────────────────────────────────


class Run:
    """한 백엔드에서 장면을 실행하며 결과를 모은다. 예외도 결과로 남긴다(이름만)."""

    def __init__(self, orchestration):
        self.o = orchestration
        self.outcomes: list = []
        self._n = 0

    def _record(self, label, fn):
        try:
            value = fn()
        except Exception as exc:  # noqa: BLE001 — 예외 이름을 결과로 비교
            self.outcomes.append((label, "raise", type(exc).__name__))
            return None
        self.outcomes.append((label, "ok", _normalize(value)))
        return value

    def query(self, action, params, requester=U):
        return self._record(f"query {action}", lambda: self.o.query(action, params, requester))

    def execute(self, action, params, requester=U, *, revise=None, reject=False):
        self._n += 1
        request_id = f"req-{self._n}"

        def go():
            self.o.propose(action, params, requester, "thread-1", request_id)
            if revise:
                self.o.revise(request_id, revise, requester)
            if reject:
                return self.o.reject(request_id).status
            return self.o.approve(request_id)

        return self._record(f"execute {action}", go), request_id


def _normalize(value):
    """비교에서 뺄 것: 시각(만든 때가 다름), 은행이 새로 발급한 재발급 신청 id(원본은 호출자 id),
    실패 문구(error_message — 원본은 예외 인자(id 등), 은행은 은행의 한국어 문구. error_type 은 비교한다)."""
    plain = _to_plain(value)

    def strip(item):
        if isinstance(item, dict):
            return {
                key: strip(val)
                for key, val in item.items()
                if key not in ("created_at", "resolved_at", "error_message") and not (key == "request_id" and val != "reissue-1")
            }
        if isinstance(item, list):
            return [strip(x) for x in item]
        return item

    return strip(plain)


def _same_on_both(bank_server_url, seed, scene):
    memory_env = build_env(seed)
    bank_env = build_bank_env(seed, bank_server_url)
    assert snapshot(memory_env) == snapshot(bank_env), "시드부터 다름"

    memory_run, bank_run = Run(memory_env.orchestration), Run(bank_env.orchestration)
    scene(memory_run)
    scene(bank_run)

    assert bank_run.outcomes == memory_run.outcomes
    assert _normalize(snapshot(bank_env)) == _normalize(snapshot(memory_env))
    return memory_run, bank_run, snapshot(bank_env)


def _result(run, index=-1):
    label, kind, value = run.outcomes[index]
    return kind, value


# README S1~S7
def test_s1_s2_s3_queries_match(bank_server_url):
    def scene(r):
        r.query("account.get_accounts", {"owner_id": U})
        r.query("account.get_total_balance", {"owner_id": U})
        r.query("account.get_account", {"account_id": ACC1})
        r.query("card.get_cards", {"owner_id": U})
        r.query("card.get_card", {"card_id": CARD})
        r.query("billing.get_unpaid_bills", {"owner_id": U})
        r.query("account.get_transactions", {"account_id": ACC1})

    memory, bank, _ = _same_on_both(bank_server_url, "S0", scene)
    assert _result(bank, 0)[1] == [
        {"account_id": ACC1, "owner_id": U, "nickname": "생활비", "balance": 500000},
        {"account_id": ACC2, "owner_id": U, "nickname": "저축", "balance": 2000000},
    ]
    assert _result(bank, 1) == ("ok", 2500000)


def test_s4_transfer_and_transactions_match(bank_server_url):
    def scene(r):
        r.execute("account.transfer", {"from_id": ACC1, "to_id": ACC2, "amount": 50000})
        r.query("account.get_transactions", {"account_id": ACC1})
        r.query("account.get_transactions", {"account_id": ACC2})

    _, bank, state = _same_on_both(bank_server_url, "S0", scene)
    assert _result(bank, 0)[1]["success"] is True
    assert state["accounts"][ACC1] == 450000 and state["accounts"][ACC2] == 2050000


def test_s5_block_card_s7_reject_lock_match(bank_server_url):
    def scene(r):
        r.execute("card.block_as_lost", {"card_id": CARD})
        r.execute("card.lock_temporarily", {"card_id": CARD}, reject=True)

    _, bank, state = _same_on_both(bank_server_url, "S0", scene)
    assert _result(bank, 1) == ("ok", "거절됨")
    assert state["cards"][CARD] == "분실정지"


def test_s6_pay_bill_match(bank_server_url):
    def scene(r):
        r.execute("billing.pay_bill", {"bill_id": BILL, "account_id": ACC1})
        r.query(
            "account.get_transactions",
            {"account_id": ACC1, "filter": TransactionFilter(transaction_type=TransactionType.BILL_PAYMENT)},
        )
        r.query("billing.get_unpaid_bills", {"owner_id": U})

    _, bank, state = _same_on_both(bank_server_url, "S0", scene)
    assert state["bills"][BILL] == "납부완료" and state["accounts"][ACC1] == 455000
    assert _result(bank, 2) == ("ok", [])


# README F1~F7 — 같은 error_type
@pytest.mark.parametrize(
    ("name", "seed", "action", "params", "requester", "expected"),
    [
        ("F1 잔액 부족", "S0", "account.transfer", {"from_id": ACC1, "to_id": ACC2, "amount": 10_000_000}, U,
         "InsufficientBalanceError"),
        ("F2 이미 낸 청구서", "S4", "billing.pay_bill", {"bill_id": BILL, "account_id": ACC1}, U,
         "BillAlreadyPaidError"),
        ("F4 분실 카드 잠금", "S1", "card.lock_temporarily", {"card_id": CARD}, U, "CardNotUsableError"),
        ("분실 카드 잠금 해제", "S1", "card.unlock", {"card_id": CARD}, U, "CardNotLockedError"),
        ("사용가능 카드 재발급", "S0", "card.request_reissue",
         {"card_id": CARD, "delivery_address": DeliveryAddress.HOME, "request_id": "r"}, U, "CardNotLostError"),
        ("중복 재발급", "S2", "card.request_reissue",
         {"card_id": CARD, "delivery_address": DeliveryAddress.WORK, "request_id": "r"}, U,
         "ReissueRequestAlreadyExistsError"),
        ("자기 자신 이체", "S0", "account.transfer", {"from_id": ACC1, "to_id": ACC1, "amount": 1000}, U,
         "AccountSelfTransferError"),
        ("없는 받는 계좌", "S0", "account.transfer", {"from_id": ACC1, "to_id": "no-such", "amount": 1000}, U,
         "AccountNotFoundError"),
        ("별명 중복", "S0", "account.rename", {"account_id": ACC1, "new_nickname": "저축"}, U,
         "DuplicateNicknameError"),
        ("금액 0", "S0", "account.transfer", {"from_id": ACC1, "to_id": ACC2, "amount": 0}, U, "ValueError"),
    ],
)
def test_failures_have_same_error_type(bank_server_url, name, seed, action, params, requester, expected):
    def scene(r):
        r.execute(action, params, requester)

    _, bank, _ = _same_on_both(bank_server_url, seed, scene)
    kind, value = _result(bank)
    assert kind == "ok" and value["success"] is False and value["error_type"] == expected, name


@pytest.mark.parametrize(
    ("name", "call", "expected"),
    [
        ("F3 남의 계좌 조회", lambda o: o.query("account.get_account", {"account_id": ACC1}, U2), "NotOwnerError"),
        ("F5 없는 계좌 조회", lambda o: o.query("account.get_account", {"account_id": "no-such"}, U),
         "AccountNotFoundError"),
        ("남의 카드 정지 제안", lambda o: o.propose("card.block_as_lost", {"card_id": CARD}, U2, "t", "x"),
         "NotOwnerError"),
        ("남의 청구서 납부 제안",
         lambda o: o.propose("billing.pay_bill", {"bill_id": BILL, "account_id": ACC3}, U2, "t", "x"),
         "NotOwnerError"),
        ("없는 재발급 신청 조회", lambda o: o.query("card.get_reissue_request", {"request_id": "nope"}, U),
         "ReissueRequestNotFoundError"),
        ("없는 청구서 납부 제안",
         lambda o: o.propose("billing.pay_bill", {"bill_id": "nope", "account_id": ACC1}, U, "t", "x"),
         "BillNotFoundError"),
    ],
)
def test_precheck_failures_raise_same_exception(bank_server_url, name, call, expected):
    memory_env, bank_env = build_env("S0"), build_bank_env("S0", bank_server_url)
    for env in (memory_env, bank_env):
        with pytest.raises(Exception) as info:
            call(env.orchestration)
        assert type(info.value).__name__ == expected, name
    assert snapshot(bank_env) == snapshot(memory_env)


def test_f6_second_approve_rejected_and_bank_debited_once(bank_server_url):
    env = build_bank_env("S0", bank_server_url)
    env.orchestration.propose("account.transfer", {"from_id": ACC1, "to_id": ACC2, "amount": 50000}, U, "t", "req")
    assert env.orchestration.approve("req").success is True
    with pytest.raises(PendingRequestNotPendingError):
        env.orchestration.approve("req")
    assert snapshot(env)["accounts"][ACC1] == 450000
    assert _transfer_out_count(env.orchestration) == 1


def test_f7_revise_then_approve_match(bank_server_url):
    def scene(r):
        r.execute("account.transfer", {"from_id": ACC2, "to_id": ACC1, "amount": 100000}, revise={"amount": 30000})

    _, bank, state = _same_on_both(bank_server_url, "S0", scene)
    assert _result(bank)[1]["success"] is True
    assert state["accounts"][ACC2] == 1970000 and state["accounts"][ACC1] == 530000


# 그 밖의 장면(golden set 이 쓰는 것)
def test_conditional_split_reissue_scenes_match(bank_server_url):
    def conditional(r):
        quote = r.query(
            "account.calculate_conditional_transfer",
            {"from_id": ACC1, "to_id": ACC2, "condition": TransferCondition(remaining_balance=100000)},
        )
        r.execute("account.confirm_conditional_transfer", {"quote": quote})
        r.query(
            "account.calculate_conditional_transfer",
            {"from_id": ACC1, "to_id": ACC2, "condition": TransferCondition(remaining_balance=100000)},
        )  # 이제 0원 → ConditionalTransferNotNeededError

    _, bank, state = _same_on_both(bank_server_url, "S0", conditional)
    assert state["accounts"][ACC1] == 100000 and state["accounts"][ACC2] == 2400000
    assert bank.outcomes[-1][1:] == ("raise", "ConditionalTransferNotNeededError")

    def split(r):
        r.execute("account.transfer_split", {"from_id": ACC1, "targets": [(ACC2, 100000), (ACC5, 50000)]})
        r.execute("account.transfer_split", {"from_id": ACC1, "targets": [(ACC2, 1), (ACC1, 1)]})

    _, bank, state = _same_on_both(bank_server_url, "S3", split)
    assert state["accounts"] == {**state["accounts"], ACC1: 350000, ACC2: 2100000, ACC5: 350000}
    assert _result(bank)[1]["error_type"] == "AccountSelfTransferError"

    def reissue(r):
        r.execute("card.request_reissue", {"card_id": CARD, "delivery_address": DeliveryAddress.HOME, "request_id": "x"})
        r.query("card.get_reissue_requests_by_card", {"card_id": CARD})

    _, _, state = _same_on_both(bank_server_url, "S1", reissue)
    assert [(x["delivery_address"], x["status"]) for x in state["reissue_by_card"][CARD]] == [("집", "접수")]

    def change_and_cancel(r):
        r.execute("card.change_delivery_address", {"request_id": "reissue-1", "new_address": DeliveryAddress.WORK})
        r.query("card.get_reissue_request", {"request_id": "reissue-1"})
        r.execute("card.cancel_reissue_request", {"request_id": "reissue-1"})
        r.execute("card.change_delivery_address", {"request_id": "reissue-1", "new_address": DeliveryAddress.HOME})

    _, bank, state = _same_on_both(bank_server_url, "S2", change_and_cancel)
    assert state["reissue_by_card"][CARD] == [{"request_id": "reissue-1", "delivery_address": "회사", "status": "취소"}]
    assert _result(bank)[1]["error_type"] == "ReissueRequestNotModifiableError"


def test_lock_unlock_rename_pay_bills_and_filter_match(bank_server_url):
    def scene(r):
        r.execute("card.lock_temporarily", {"card_id": CARD})
        r.execute("card.lock_temporarily", {"card_id": CARD})  # CardNotUsableError
        r.execute("card.unlock", {"card_id": CARD})
        r.execute("account.rename", {"account_id": ACC1, "new_nickname": "  용돈  "})
        r.execute("billing.pay_bills", {"account_id": ACC1, "bill_ids": [BILL]})
        r.execute("billing.pay_bills", {"account_id": ACC1, "bill_ids": [BILL]})  # 이미 낸 건 COMPLETED
        r.query("account.get_accounts", {"owner_id": U})

    _same_on_both(bank_server_url, "S6", lambda r: r.execute("card.unlock", {"card_id": CARD}))
    _, bank, state = _same_on_both(bank_server_url, "S0", scene)
    assert state["accounts"][ACC1] == 455000 and state["cards"][CARD] == "사용가능"
    assert _result(bank)[1][0]["nickname"] == "용돈"

    def filtered(r):
        r.query("account.get_transactions", {"account_id": ACC1, "filter": TransactionFilter(min_amount=100000)})

    _, bank, _ = _same_on_both(bank_server_url, "S5", filtered)
    assert [(t["transaction"]["amount"]) for t in _result(bank)[1]] == [200000]


def test_stale_conditional_transfer_same_on_both(bank_server_url):
    """계산(승인 카드) 뒤 잔액이 바뀌면 실행하지 않고 StaleConditionalTransferError(은행은 409 BALANCE_CHANGED)."""

    def scene(r):
        quote = r.query(
            "account.calculate_conditional_transfer",
            {"from_id": ACC1, "to_id": ACC2, "condition": TransferCondition(remaining_balance=100000)},
        )
        r.o.propose("account.confirm_conditional_transfer", {"quote": quote}, U, "t", "cond")
        r.execute("account.transfer", {"from_id": ACC1, "to_id": ACC2, "amount": 1000})
        r._record("approve cond", lambda: r.o.approve("cond"))

    _, bank, state = _same_on_both(bank_server_url, "S0", scene)
    assert _result(bank)[1]["error_type"] == "StaleConditionalTransferError"
    assert state["accounts"][ACC1] == 499000


# ── D1 멱등 키 ─────────────────────────────────────────────────────────


class SpyTransport(httpx.BaseTransport):
    """실제 서버로 보내고 기록한다. drop=(메서드, 경로)면 그 첫 요청의 응답을 받고 나서 버리고 끊긴 것처럼."""

    def __init__(self, drop: tuple[str, str] | None = None):
        self._inner = httpx.HTTPTransport()
        self._drop = drop
        self.log: list[dict] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        response = self._inner.handle_request(request)
        response.read()
        self.log.append(
            {
                "method": request.method,
                "path": request.url.path,
                "key": request.headers.get("Idempotency-Key"),
                "status": response.status_code,
                "replayed": response.headers.get("Idempotent-Replayed"),
            }
        )
        if self._drop == (request.method, request.url.path):
            self._drop = None
            response.close()
            raise httpx.ReadError("응답이 끊김(시험)", request=request)
        return response

    def close(self) -> None:
        self._inner.close()

    def posts(self, path):
        return [entry for entry in self.log if entry["method"] == "POST" and entry["path"] == path]


def _orchestration(base_url, transport=None, pending=None):
    shared_client, provider, _ = _bank_client(base_url)
    client = BankClient(base_url, transport=transport, retry_backoff=0.01) if transport else shared_client
    return assemble_bank_orchestration(
        client=client,
        session_provider=provider,
        pending_repo=pending or MemoryPendingRepository(),
        completed_repo=MemoryCompletedRequestRepository(),
    )


def _transfer_out_count(orchestration) -> int:
    views = orchestration.query(
        "account.get_transactions",
        {"account_id": ACC1, "filter": TransactionFilter(transaction_type=TransactionType.TRANSFER_OUT)},
        U,
    )
    return len(views)


def test_approve_rerun_after_lost_result_debits_once(bank_server_url):
    """은행은 실행했는데 에이전트가 결과를 잃음(프로세스가 죽음) → 대기 요청 그대로 다시 approve → 같은 키라 재생."""
    build_bank_env("S0", bank_server_url)
    spy = SpyTransport()
    first = _orchestration(bank_server_url, spy)
    request = first.propose("account.transfer", {"from_id": ACC1, "to_id": ACC2, "amount": 50000}, U, "t", "call-77")
    saved_before_approve = copy.deepcopy(request)
    assert first.approve("call-77").success is True

    pending = MemoryPendingRepository()
    pending.save(saved_before_approve)  # 재시작한 프로세스가 본 상태: 아직 PENDING
    second = _orchestration(bank_server_url, spy, pending)
    result = second.approve("call-77")

    assert result.success is True
    posts = spy.posts("/v1/transfers")
    assert [(p["key"], p["status"], p["replayed"]) for p in posts] == [
        ("call-77", 201, None),
        ("call-77", 201, "true"),
    ]
    assert _bank_state(bank_server_url)["accounts"][ACC1] == 450000
    assert _transfer_out_count(second) == 1


def _bank_state(base_url) -> dict:
    http = _bank_client(base_url)[2]
    return http.get("/v1/_test/snapshot").json()["data"]


def test_dropped_response_is_resent_with_same_key_and_debits_once(bank_server_url):
    build_bank_env("S0", bank_server_url)
    spy = SpyTransport(drop=("POST", "/v1/transfers"))
    orchestration = _orchestration(bank_server_url, spy)
    orchestration.propose("account.transfer", {"from_id": ACC1, "to_id": ACC2, "amount": 50000}, U, "t", "call-88")

    result = orchestration.approve("call-88")

    assert result.success is True
    posts = spy.posts("/v1/transfers")
    assert [(p["key"], p["replayed"]) for p in posts] == [("call-88", None), ("call-88", "true")]
    assert _bank_state(bank_server_url)["accounts"][ACC1] == 450000
    assert _transfer_out_count(orchestration) == 1


def test_bank_rejects_same_key_with_different_body(bank_server_url):
    """은행 409 IDEMPOTENCY_KEY_REUSED → IdempotencyConflictError(두 번째는 실행 안 됨)."""
    build_bank_env("S0", bank_server_url)
    client, provider, _ = _bank_client(bank_server_url)
    services = build_bank_services(client)
    with bank_credentials(provider.credentials_for(U)):
        with bind_request_id("same-key"):
            services.account_transfer.transfer(ACC1, ACC2, 1000)
        with bind_request_id("same-key"), pytest.raises(IdempotencyConflictError):
            services.account_transfer.transfer(ACC1, ACC2, 2000)
    assert _bank_state(bank_server_url)["accounts"][ACC1] == 499000


# ── D3 승인 내용 해시 ──────────────────────────────────────────────────


def test_params_changed_after_proposal_is_not_executed(bank_server_url):
    build_bank_env("S0", bank_server_url)
    spy = SpyTransport()
    pending = MemoryPendingRepository()
    orchestration = _orchestration(bank_server_url, spy, pending)
    orchestration.propose("account.transfer", {"from_id": ACC1, "to_id": ACC2, "amount": 50000}, U, "t", "req-m")
    before = _bank_state(bank_server_url)
    pending.find_by_id("req-m").params["to_id"] = ACC3  # 승인 카드 뒤 저장소 변조

    result = orchestration.approve("req-m")

    assert (result.success, result.error_type) == (False, "ApprovalMismatchError")
    assert spy.posts("/v1/transfers") == []
    assert _bank_state(bank_server_url) == before


def test_same_request_id_different_params_conflicts(bank_server_url):
    build_bank_env("S0", bank_server_url)
    orchestration = _orchestration(bank_server_url)
    orchestration.propose("account.transfer", {"from_id": ACC1, "to_id": ACC2, "amount": 50000}, U, "t", "req-c")
    with pytest.raises(IdempotencyConflictError):
        orchestration.propose("account.transfer", {"from_id": ACC1, "to_id": ACC2, "amount": 60000}, U, "t", "req-c")
    assert orchestration.find_request("req-c").params["amount"] == 50000


# ── D4 사용자 토큰 ─────────────────────────────────────────────────────


def test_service_call_without_token_does_not_reach_bank(bank_server_url):
    spy = SpyTransport()
    services = build_bank_services(BankClient(bank_server_url, transport=spy))
    with pytest.raises(BankCredentialsMissingError):
        services.account_query.get_accounts(U)
    with bind_request_id("no-token"), pytest.raises(BankCredentialsMissingError):
        services.account_transfer.transfer(ACC1, ACC2, 1000)
    assert spy.log == []


def test_other_users_token_cannot_move_my_money(bank_server_url):
    build_bank_env("S0", bank_server_url)
    before = _bank_state(bank_server_url)
    client, provider, _ = _bank_client(bank_server_url)

    # 1) 승인 전 빠른 거절: demo-user-2 가 demo-acc-1 에서 이체 제안 → 은행 403 → NotOwnerError
    orchestration = _orchestration(bank_server_url)
    with pytest.raises(NotOwnerError):
        orchestration.propose("account.transfer", {"from_id": ACC1, "to_id": ACC3, "amount": 1000}, U2, "t", "x1")

    # 2) 사전 검사를 건너뛰어도 은행이 최종 판단(D4): demo-user-2 토큰으로 직접 실행 → NotOwnerError
    services = build_bank_services(client)
    with bank_credentials(provider.credentials_for(U2)), bind_request_id("x2"), pytest.raises(NotOwnerError):
        services.account_transfer.transfer(ACC1, ACC3, 1000)

    # 3) 저장된 대기 요청의 요청자가 바뀌어도 approve 는 그 요청자 토큰으로 → 은행 403 → 실행 안 됨
    pending = MemoryPendingRepository()
    orchestration = _orchestration(bank_server_url, pending=pending)
    orchestration.propose("account.transfer", {"from_id": ACC1, "to_id": ACC3, "amount": 1000}, U, "t", "x3")
    pending.find_by_id("x3").requester_id = U2
    result = orchestration.approve("x3")
    assert (result.success, result.error_type) == (False, "NotOwnerError")
    assert orchestration.find_request("x3").status is PendingStatus.FAILED

    assert _bank_state(bank_server_url) == before


# ── 조립(wiring) — CLI 가 쓰는 경로 ─────────────────────────────────────


def test_build_orchestration_bank_with_json_pending_survives_restart(bank_server_url, tmp_path):
    """CLI 의 LANGGRAPH_MINI_BACKEND=bank 경로: 은행으로 실행하고 승인 대기는 JSON 파일 — 재시작 뒤 이어서 승인."""
    from langgraph_mini.agent.wiring import build_orchestration_bank

    build_bank_env("S0", bank_server_url)
    first = build_orchestration_bank(bank_server_url, data_dir=tmp_path)
    assert [a.account_id for a in first.query("account.get_accounts", {"owner_id": U}, U)] == [ACC1, ACC2]
    first.propose("account.transfer", {"from_id": ACC1, "to_id": ACC2, "amount": 70000}, U, "cli", "call-cli")

    restarted = build_orchestration_bank(bank_server_url, data_dir=tmp_path)
    (pending,) = restarted.get_pending("cli")
    assert pending.params_hash is not None
    assert restarted.approve(pending.request_id).success is True
    assert _bank_state(bank_server_url)["accounts"][ACC1] == 430000
