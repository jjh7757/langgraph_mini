"""승인 내용 해시(params_hash · D3)와 같은 request_id 다른 params(IdempotencyConflictError) — 백엔드 무관.

메모리 저장소로 Orchestration 동작을 보고, JSON · Redis · Postgres 저장소에서 해시가 저장 · 복원되는지 본다
(Redis · Postgres 는 TEST_REDIS_URL · TEST_DATABASE_URL 이 없으면 건너뜀 — 기존 시험과 같은 방식).
"""

import copy
from datetime import date, datetime

import pytest

from langgraph_mini.account.domain import Account
from langgraph_mini.account.repository import MemoryAccountRepository
from langgraph_mini.account.services.transfer import ConditionalTransferQuote
from langgraph_mini.account.transaction_repository import MemoryTransactionRepository
from langgraph_mini.agent.assembly import assemble_orchestration
from langgraph_mini.billing.repository import MemoryBillRepository
from langgraph_mini.card.domain import Card, CardKind, DeliveryAddress
from langgraph_mini.card.repository import MemoryCardRepository
from langgraph_mini.card.reissue_request_repository import MemoryReissueRequestRepository
from langgraph_mini.orchestration.call_context import (
    bind_request_id,
    current_request_id,
    next_idempotency_key,
)
from langgraph_mini.orchestration.completed_repository import MemoryCompletedRequestRepository
from langgraph_mini.orchestration.completed_repository_json import JsonCompletedRequestRepository
from langgraph_mini.orchestration.domain import (
    IdempotencyConflictError,
    PendingRequest,
    PendingStatus,
)
from langgraph_mini.orchestration.params_hash import compute_params_hash
from langgraph_mini.orchestration.pending_repository import MemoryPendingRepository
from langgraph_mini.orchestration.pending_repository_json import JsonPendingRepository


def _build(pending_repo=None, completed_repo=None):
    account_repo = MemoryAccountRepository()
    account_repo.save(Account(account_id="a1", owner_id="u1", nickname="생활비", balance=100000))
    account_repo.save(Account(account_id="a2", owner_id="u1", nickname="저축", balance=0))
    card_repo = MemoryCardRepository()
    card_repo.save(Card(card_id="c1", account_id="a1", name="생활비 카드", kind=CardKind.CHECK))
    orchestration = assemble_orchestration(
        account_repo=account_repo,
        transaction_repo=MemoryTransactionRepository(),
        card_repo=card_repo,
        reissue_repo=MemoryReissueRequestRepository(),
        bill_repo=MemoryBillRepository(),
        pending_repo=pending_repo or MemoryPendingRepository(),
        completed_repo=completed_repo or MemoryCompletedRequestRepository(),
    )
    return orchestration, account_repo


TRANSFER = {"from_id": "a1", "to_id": "a2", "amount": 10000}


# ── 해시 자체 ──────────────────────────────────────────────────────────


def test_params_hash_is_stable_across_tuple_list_and_key_order():
    a = compute_params_hash("account.transfer_split", {"from_id": "a1", "targets": [("a2", 1), ("a3", 2)]})
    b = compute_params_hash("account.transfer_split", {"targets": [["a2", 1], ["a3", 2]], "from_id": "a1"})
    assert a == b
    assert a != compute_params_hash("account.transfer_split", {"from_id": "a1", "targets": [("a2", 1)]})
    assert a != compute_params_hash("account.transfer", {"from_id": "a1", "targets": [("a2", 1), ("a3", 2)]})


def test_params_hash_handles_enum_and_dataclass_params():
    quote = ConditionalTransferQuote(from_id="a1", to_id="a2", amount=1, balance_snapshot=2)
    assert compute_params_hash("x", {"quote": quote}) == compute_params_hash(
        "x", {"quote": copy.deepcopy(quote)}
    )
    assert compute_params_hash("x", {"d": DeliveryAddress.HOME}) != compute_params_hash(
        "x", {"d": DeliveryAddress.WORK}
    )


# ── propose · revise · approve ─────────────────────────────────────────


def test_propose_stores_hash_and_revise_updates_only_current_hash():
    orchestration, _ = _build()
    request = orchestration.propose("account.transfer", dict(TRANSFER), "u1", "t1", "req-1")
    original = compute_params_hash("account.transfer", TRANSFER)
    assert request.params_hash == original
    assert request.proposed_params_hash == original

    revised = orchestration.revise("req-1", {"amount": 5000}, "u1")
    assert revised.params_hash == compute_params_hash("account.transfer", {**TRANSFER, "amount": 5000})
    assert revised.proposed_params_hash == original


def test_propose_same_request_id_same_params_returns_existing_even_after_revise():
    """interrupt 재개로 tool 이 다시 실행되면 처음 인자 그대로 propose 가 다시 온다 — revise 뒤에도 같은 요청."""
    orchestration, _ = _build()
    orchestration.propose("account.transfer", dict(TRANSFER), "u1", "t1", "req-1")
    orchestration.revise("req-1", {"amount": 5000}, "u1")

    again = orchestration.propose("account.transfer", dict(TRANSFER), "u1", "t1", "req-1")

    assert again.params["amount"] == 5000
    assert again.status is PendingStatus.PENDING


def test_propose_same_request_id_different_params_raises_conflict():
    orchestration, _ = _build()
    orchestration.propose("account.transfer", dict(TRANSFER), "u1", "t1", "req-1")

    with pytest.raises(IdempotencyConflictError):
        orchestration.propose("account.transfer", {**TRANSFER, "amount": 99999}, "u1", "t1", "req-1")
    with pytest.raises(IdempotencyConflictError):
        orchestration.propose("card.lock_temporarily", {"card_id": "c1"}, "u1", "t1", "req-1")


def test_propose_conflict_also_checked_against_completed_request():
    orchestration, accounts = _build()
    orchestration.propose("account.transfer", dict(TRANSFER), "u1", "t1", "req-1")
    assert orchestration.approve("req-1").success is True

    assert orchestration.propose("account.transfer", dict(TRANSFER), "u1", "t1", "req-1").status is (
        PendingStatus.EXECUTED
    )
    with pytest.raises(IdempotencyConflictError):
        orchestration.propose("account.transfer", {**TRANSFER, "amount": 1}, "u1", "t1", "req-1")
    assert accounts.find_by_id("a1").balance == 90000


def test_approve_refuses_when_params_changed_after_proposal():
    orchestration, accounts = _build()
    request = orchestration.propose("account.transfer", dict(TRANSFER), "u1", "t1", "req-1")
    request.params["amount"] = 90000  # 승인 카드를 띄운 뒤 저장소의 params 가 바뀜(변조 흉내)

    result = orchestration.approve("req-1")

    assert result.success is False
    assert result.error_type == "ApprovalMismatchError"
    assert accounts.find_by_id("a1").balance == 100000
    assert orchestration.get_history("t1")[0].status is PendingStatus.FAILED


def test_approve_after_revise_executes_revised_params():
    orchestration, accounts = _build()
    orchestration.propose("account.transfer", dict(TRANSFER), "u1", "t1", "req-1")
    orchestration.revise("req-1", {"amount": 5000}, "u1")

    assert orchestration.approve("req-1").success is True
    assert accounts.find_by_id("a1").balance == 95000


def test_request_saved_before_hash_existed_is_still_approvable():
    """해시 칸이 생기기 전에 저장된 대기 요청(params_hash=None)은 검사 없이 예전처럼 처리."""
    pending = MemoryPendingRepository()
    pending.save(
        PendingRequest(
            request_id="old", thread_id="t1", requester_id="u1", action="account.transfer", params=dict(TRANSFER)
        )
    )
    orchestration, accounts = _build(pending_repo=pending)

    assert orchestration.propose("account.transfer", {**TRANSFER, "amount": 1}, "u1", "t1", "old").params == TRANSFER
    assert orchestration.approve("old").success is True
    assert accounts.find_by_id("a1").balance == 90000


def test_find_request_prefers_completed_then_pending():
    orchestration, _ = _build()
    assert orchestration.find_request("req-1") is None
    orchestration.propose("account.transfer", dict(TRANSFER), "u1", "t1", "req-1")
    assert orchestration.find_request("req-1").status is PendingStatus.PENDING
    orchestration.approve("req-1")
    assert orchestration.find_request("req-1").status is PendingStatus.EXECUTED


# ── 실행 중 request_id(은행 Idempotency-Key 근거) ───────────────────────


def test_call_context_keys_are_deterministic_per_request():
    assert current_request_id() is None and next_idempotency_key() is None
    with bind_request_id("req-9"):
        assert current_request_id() == "req-9"
        assert [next_idempotency_key() for _ in range(3)] == ["req-9", "req-9:1", "req-9:2"]
    with bind_request_id("req-9"):  # 같은 요청을 다시 실행하면 같은 순서 · 같은 키
        assert next_idempotency_key() == "req-9"
    assert current_request_id() is None


def test_approve_binds_request_id_and_requester_scope_only_during_execution():
    seen = []

    def scope(requester_id):
        import contextlib

        @contextlib.contextmanager
        def cm():
            seen.append(("enter", requester_id, current_request_id()))
            yield
            seen.append(("exit", requester_id))

        return cm()

    orchestration, _ = _build()
    orchestration._requester_scope = scope  # 은행 백엔드가 넘기는 훅 자리
    orchestration.propose("account.transfer", dict(TRANSFER), "u1", "t1", "req-1")
    orchestration.approve("req-1")

    # propose 의 소유권 검사(요청 id 없음) → approve 실행(요청 id 있음)
    assert seen == [("enter", "u1", None), ("exit", "u1"), ("enter", "u1", "req-1"), ("exit", "u1")]
    assert current_request_id() is None


# ── 저장소 왕복 ────────────────────────────────────────────────────────


def _hashed_request(status=PendingStatus.PENDING) -> PendingRequest:
    return PendingRequest(
        request_id="req-h",
        thread_id="t-h",
        requester_id="u1",
        action="account.transfer",
        params=dict(TRANSFER),
        status=status,
        created_at=datetime(2026, 12, 1, 9, 0),
        params_hash="h-current",
        proposed_params_hash="h-proposed",
    )


def test_json_repositories_round_trip_hashes(tmp_path):
    JsonPendingRepository(tmp_path / "p.json").save(_hashed_request())
    JsonCompletedRequestRepository(tmp_path / "c.json").save(_hashed_request(PendingStatus.EXECUTED))

    pending = JsonPendingRepository(tmp_path / "p.json").find_by_id("req-h")
    completed = JsonCompletedRequestRepository(tmp_path / "c.json").find_by_request_id("req-h")
    for request in (pending, completed):
        assert (request.params_hash, request.proposed_params_hash) == ("h-current", "h-proposed")


def test_json_pending_written_before_hash_fields_still_loads(tmp_path):
    path = tmp_path / "p.json"
    path.write_text(
        '{"old": {"__dataclass__": "langgraph_mini.orchestration.domain.PendingRequest", "fields": {'
        '"request_id": "old", "thread_id": "t", "requester_id": "u1", "action": "account.transfer",'
        '"params": {"from_id": "a1", "to_id": "a2", "amount": 1},'
        '"status": {"__enum__": "langgraph_mini.orchestration.domain.PendingStatus", "value": "대기"},'
        '"result": null, "created_at": {"__datetime__": "2026-12-01T09:00:00"}, "resolved_at": null}}}',
        encoding="utf-8",
    )
    request = JsonPendingRepository(path).find_by_id("old")
    assert request.params_hash is None and request.proposed_params_hash is None


def test_redis_pending_round_trips_hashes(redis_client):
    from langgraph_mini.orchestration.pending_repository_redis import RedisPendingRepository

    repo = RedisPendingRepository(redis_client)
    repo.save(_hashed_request())
    found = repo.find_by_id("req-h")
    assert (found.params_hash, found.proposed_params_hash) == ("h-current", "h-proposed")


def test_sql_completed_round_trips_hashes(pg_conn):
    from langgraph_mini.orchestration.completed_repository_sql import SqlCompletedRequestRepository

    repo = SqlCompletedRequestRepository()
    repo.save(_hashed_request(PendingStatus.EXECUTED))
    found = repo.find_by_request_id("req-h")
    assert (found.params_hash, found.proposed_params_hash) == ("h-current", "h-proposed")
    assert found.created_at.date() == date(2026, 12, 1)
