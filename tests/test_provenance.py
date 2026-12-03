"""값 출처 검사(6단계 가) — 금액 파서 · 규칙 · Orchestration 단위 시험. golden set 사례로 보는 오탐 점검은
tests/test_provenance_golden.py(memory) · tests/test_provenance_hub.py(다른 은행)."""

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from langgraph_mini.account.services.transfer import ConditionalTransferQuote
from langgraph_mini.agent.conversation import evidence_from_messages, labels_from_messages
from langgraph_mini.orchestration.amounts import amounts_in_text
from langgraph_mini.orchestration.provenance import (
    Evidence,
    UnsourcedValueError,
    account_numbers_in_text,
    check,
    is_account_number,
    observe_tool_result,
    sourced_conditional,
    sourced_interbank,
    sourced_split,
    sourced_transfer,
)

# ── 금액 파서 ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "text, expected",
    [
        ("5만 원", {50000}),
        ("5만원", {50000}),
        ("10만 보내 줘", {100000}),
        ("만 오천 원", {15000}),
        ("삼만 원", {30000}),
        ("삼만 오천 원 옮겨 줘", {35000}),
        ("3만5천원", {35000}),
        ("1만 5천 원", {15000}),
        ("30,000원", {30000}),
        ("50000원", {50000}),
        ("30000 보내", {30000}),
        ("백만 원", {1000000}),
        ("100만 원", {1000000}),
        ("십만 보내", {100000}),
        ("만 원", {10000}),
        ("2.5만 원", {25000}),
        ("1억 2천만 원", {120000000}),
        ("생활비에 10만 원만 남기고", {100000}),  # "원만"의 "만"은 조사
        ("저축에 10만 원, 여행 자금에 5만 원", {100000, 50000}),
        ("아니 3만 원으로 바꿔줘", {30000}),
    ],
)
def test_amounts_in_text_reads_korean_amounts(text, expected):
    assert amounts_in_text(text) == expected


@pytest.mark.parametrize("text", ["이체해줘", "오늘 날씨 어때", "조금만 보내 줘", "돈 좀 보내 줘", "그거 다 옮겨 줘",
                                  "이영희한테", "110-123-0001", "demo-acc-2로", "백화점"])
def test_amounts_in_text_ignores_non_amounts(text):
    assert amounts_in_text(text) == set()


def test_account_number_format_and_text():
    assert is_account_number("110-123-0001") and is_account_number("901-0002-01") and is_account_number("1101230001")
    assert not is_account_number("철수") and not is_account_number("123") and not is_account_number("110--123")
    assert not is_account_number("demo-acc-3") and not is_account_number("1" * 21)
    assert account_numbers_in_text("902은행 110-123-0001 김철수님께") == {"1101230001"}
    assert "1101230001" in account_numbers_in_text("110 123 0001 로 보내")


# ── 규칙 ────────────────────────────────────────────────────────────────


def _ev(*users, seen=(), turn=()):
    return Evidence(tuple(users), tuple(observe_tool_result(t, a) for t, a in seen),
                    tuple(observe_tool_result(t, a) for t, a in turn))


ACCOUNTS_JSON = '[{"account_id": "demo-acc-1", "nickname": "생활비", "balance": 500000}, ' \
                '{"account_id": "demo-acc-2", "nickname": "저축", "balance": 2000000}]'


def test_amount_from_user_words_or_seen_result_but_not_this_turn():
    params = {"from_id": "demo-acc-1", "to_id": "demo-acc-2", "amount": 500000}
    # 이번 차례에 LLM 이 조회한 잔액(사용자는 못 봄) — "돈 좀 보내 줘" 뒤 잔액 전부
    problems = check(sourced_transfer(params), _ev("생활비 돈 저축으로 보내 줘", turn=[(ACCOUNTS_JSON, {})]))
    assert [p.field for p in problems] == ["금액"]
    # 앞 차례에 보인 잔액 — "그거 다 옮겨 줘"
    assert check(sourced_transfer(params), _ev("잔액 얼마야?", "그거 다 저축으로 옮겨 줘", seen=[(ACCOUNTS_JSON, {})])) == []
    assert check(sourced_transfer({**params, "amount": 50000}), _ev("저축으로 5만 원", turn=[(ACCOUNTS_JSON, {})])) == []


def test_receiving_account_number_needs_format_and_user_words():
    ib = {"from_id": "demo-acc-1", "to_bank": "902", "to_account": "철수", "amount": 50000, "holder_name": "김철수"}
    problems = check(sourced_interbank(ib), _ev("902은행 김철수님께 5만 원 보내 줘"))
    assert [p.field for p in problems] == ["받는 계좌"] and "형식" in problems[0].reason
    ok = {**ib, "to_account": "110-123-0001"}
    assert check(sourced_interbank(ok), _ev("902은행 110-123-0001 김철수님께 5만 원")) == []
    # 수취 조회가 받은 계좌번호를 되돌려 준 것은 출처가 아니다(지어낸 번호를 조회해 되받는 고리)
    echo = ('{"to_bank": "902", "to_account": "110-123-0009", "holder_name": "김철수"}',
            {"to_bank": "902", "to_account": "110-123-0009"})
    assert [p.field for p in check(sourced_interbank({**ib, "to_account": "110-123-0009"}),
                                   _ev("902은행 김철수님께 5만 원", turn=[echo], seen=[echo]))] == ["받는 계좌"]
    assert [p.field for p in check(sourced_interbank({**ok, "to_bank": "903"}),
                                   _ev("902은행 110-123-0001 김철수님께 5만 원"))] == ["받는 은행"]


def test_internal_id_from_lookup_or_own_account_but_not_invented():
    params = {"from_id": "demo-acc-1", "to_id": "demo-acc-3", "amount": 30000}
    assert [p.field for p in check(sourced_transfer(params), _ev("철수한테 3만 원"), lambda a: a in {"demo-acc-1"})] == [
        "받는 계좌"]
    assert check(sourced_transfer({**params, "to_id": "demo-acc-2"}), _ev("저축으로 3만 원", turn=[(ACCOUNTS_JSON, {})])) == []
    assert check(sourced_transfer({**params, "to_id": "demo-acc-2"}), _ev("저축으로 3만 원"), lambda a: a == "demo-acc-2") == []


def test_internal_id_in_user_words_is_not_a_source():
    """내부 계좌 id 는 시스템이 준 값 — 사용자 말에 글자로 있어도 출처가 아니다(본인 계좌 · 조회 결과의 id 만)."""
    own = lambda a: a in {"demo-acc-1", "demo-acc-2"}  # noqa: E731 — 요청자 본인 계좌
    name = {"from_id": "demo-acc-1", "to_id": "철수", "amount": 30000}
    problems = check(sourced_transfer(name), _ev("철수한테 생활비에서 3만 원 보내 줘."), own)
    assert [(p.field, p.value) for p in problems] == [("받는 계좌", "철수")]
    assert check(sourced_transfer(name), _ev("철수한테 생활비에서 3만 원 보내 줘.")) != []  # 소유권 검사 없이도
    # 계좌 목록을 조회했어도 '철수'는 그 결과에 없다
    assert check(sourced_transfer(name), _ev("철수한테 생활비에서 3만 원 보내 줘.", turn=[(ACCOUNTS_JSON, {})]), own) != []
    # 사용자 말에만 있는 남의 내부 id 도 막힘(사용자가 id 를 그대로 말해도)
    other = {**name, "to_id": "demo-acc-3"}
    assert [p.value for p in check(sourced_transfer(other), _ev("demo-acc-3 으로 3만 원 보내 줘"), own)] == ["demo-acc-3"]
    assert [p.value for p in check(sourced_transfer(other), _ev("저축으로 3만 원", "아니 demo-acc-3 으로"), own)] == [
        "demo-acc-3"]
    # 본인 계좌는 사용자 말에 id 가 있든 없든 통과
    assert check(sourced_transfer({**name, "to_id": "demo-acc-2"}), _ev("demo-acc-2 로 3만 원 보내 줘"), own) == []
    # 조회 결과에 나온 id 는 통과(계좌 목록 · 같은 은행 수취 조회가 돌려준 id) — 보인 결과든 이번 차례 결과든
    lookup = ('{"to_account": "901-0002-01", "account_id": "demo-acc-3", "holder_name": "김철수"}',
              {"to_account": "901-0002-01"})
    assert check(sourced_transfer(other), _ev("901-0002-01 로 3만 원", turn=[lookup]), own) == []
    assert check(sourced_transfer(other), _ev("철수 계좌 찾아 줘", "거기로 3만 원", seen=[lookup]), own) == []
    # 조회 입력으로 넣은 id 를 되받은 것은 출처가 아님
    echo = ('{"account_id": "demo-acc-3", "balance": 7}', {"account_id": "demo-acc-3"})
    assert check(sourced_transfer(other), _ev("demo-acc-3 으로 3만 원", turn=[echo]), own) != []
    # 나눠 이체의 계좌도 같은 규칙
    split = {"from_id": "demo-acc-1", "targets": [("demo-acc-2", 10000), ("demo-acc-3", 20000)]}
    assert [p.value for p in check(sourced_split(split), _ev("demo-acc-2 에 1만 원, demo-acc-3 에 2만 원"), own)] == [
        "demo-acc-3"]


def test_split_and_conditional_values():
    split = {"from_id": "demo-acc-1", "targets": [("demo-acc-2", 100000), ("demo-acc-5", 55000)]}
    ev = _ev("저축에 10만 원, 여행 자금에 5만 원", turn=[(ACCOUNTS_JSON.replace("demo-acc-2", "demo-acc-5"), {}),
                                                (ACCOUNTS_JSON, {})])
    assert [(p.field, p.value) for p in check(sourced_split(split), ev)] == [("금액", 55000)]
    quote = {"quote": ConditionalTransferQuote("demo-acc-1", "demo-acc-2", 400000, 500000)}
    assert check(sourced_conditional(quote), _ev("10만 원만 남기고 저축으로", turn=[(ACCOUNTS_JSON, {})])) == []
    whole = {"quote": ConditionalTransferQuote("demo-acc-1", "demo-acc-2", 500000, 500000)}  # 남길 금액 0
    assert check(sourced_conditional(whole), _ev("생활비 돈 저축으로", turn=[(ACCOUNTS_JSON, {})])) != []
    assert check(sourced_conditional(whole), _ev("잔액?", "그거 다 옮겨", seen=[(ACCOUNTS_JSON, {})])) == []


def test_failure_and_needs_confirmation_results_are_not_evidence():
    assert observe_tool_result("확인 필요(UnsourcedValueError): 금액 500,000원", {"amount": 500000}).numbers == frozenset()
    assert observe_tool_result("실패(InterbankSameBankError): 901-0002-01", {}).strings == frozenset()


def test_evidence_from_graph_messages_splits_seen_and_turn_and_drops_echo():
    messages = [
        HumanMessage(content="잔액 얼마야?"),
        AIMessage(content="", tool_calls=[{"name": "get_my_accounts", "args": {}, "id": "a"}]),
        ToolMessage(content=ACCOUNTS_JSON, tool_call_id="a"),
        AIMessage(content="500,000원입니다."),
        HumanMessage(content="그거 다 옮겨 줘"),
        AIMessage(content="", tool_calls=[{"name": "get_account", "args": {"account_id": "demo-acc-9"}, "id": "b"}]),
        ToolMessage(content='{"account_id": "demo-acc-9", "balance": 7}', tool_call_id="b"),
    ]
    ev = evidence_from_messages(messages)
    assert ev.user_texts == ("잔액 얼마야?", "그거 다 옮겨 줘")
    assert 500000 in ev.seen_numbers() and 7 not in ev.seen_numbers()
    assert "demo-acc-9" not in ev.tool_strings()  # 입력을 되돌려 준 값
    assert labels_from_messages(messages) == {"demo-acc-1": "생활비", "demo-acc-2": "저축"}


def _build():
    from langgraph_mini.account.domain import Account
    from langgraph_mini.account.repository import MemoryAccountRepository
    from langgraph_mini.account.transaction_repository import MemoryTransactionRepository
    from langgraph_mini.agent.assembly import assemble_orchestration
    from langgraph_mini.billing.repository import MemoryBillRepository
    from langgraph_mini.card.reissue_request_repository import MemoryReissueRequestRepository
    from langgraph_mini.card.repository import MemoryCardRepository
    from langgraph_mini.orchestration.completed_repository import MemoryCompletedRequestRepository
    from langgraph_mini.orchestration.pending_repository import MemoryPendingRepository

    accounts = MemoryAccountRepository()
    accounts.save(Account(account_id="a1", owner_id="u1", nickname="생활비", balance=1000))
    accounts.save(Account(account_id="a2", owner_id="u1", nickname="저축", balance=0))
    return assemble_orchestration(
        account_repo=accounts, transaction_repo=MemoryTransactionRepository(), card_repo=MemoryCardRepository(),
        reissue_repo=MemoryReissueRequestRepository(), bill_repo=MemoryBillRepository(),
        pending_repo=MemoryPendingRepository(), completed_repo=MemoryCompletedRequestRepository(),
    )


def test_orchestration_blocks_unsourced_proposal_and_keeps_no_pending():
    orchestration = _build()
    with pytest.raises(UnsourcedValueError) as exc:
        orchestration.propose("account.transfer", {"from_id": "a1", "to_id": "a2", "amount": 700}, "u1", "t1", "r1",
                              evidence=Evidence(("a1에서 a2로 보내 줘",)))
    assert "금액 700원" in exc.value.message and orchestration.get_pending("t1") == []
    # 사람이 화면 칸에 넣은 값(REST)은 evidence 없이 — 검사하지 않음
    assert orchestration.propose("account.transfer", {"from_id": "a1", "to_id": "a2", "amount": 700}, "u1", "t1", "r2")
    # 이미 있는 요청을 같은 내용으로 다시(재실행)는 검사하지 않고 처음 것
    again = orchestration.propose("account.transfer", {"from_id": "a1", "to_id": "a2", "amount": 700}, "u1", "t1", "r2",
                                  evidence=Evidence())
    assert again.request_id == "r2"


def test_revise_with_value_not_in_reply_is_refused():
    orchestration = _build()
    ev = Evidence(("a1에서 a2로 500원 보내 줘",))
    orchestration.propose("account.transfer", {"from_id": "a1", "to_id": "a2", "amount": 500}, "u1", "t1", "r1", evidence=ev)
    with pytest.raises(UnsourcedValueError):
        orchestration.revise("r1", {"amount": 900}, "u1", evidence=ev.with_reply("아니 좀 더 보내"))
    assert orchestration.get_pending("t1")[0].params["amount"] == 500
    revised = orchestration.revise("r1", {"amount": 300}, "u1", evidence=ev.with_reply("아니 300원으로"))
    assert revised.params["amount"] == 300
