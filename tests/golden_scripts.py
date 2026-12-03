"""golden set 사례마다 "기대 흐름"을 흉내 내는 가짜 LLM 대본(6단계 — 출처 검사의 오탐 · 막음 점검).

실제 Gemini 없이 사례의 기대 흐름(조회 → 실행 도구 → 승인 → 답)을 그대로 돌려, 출처 검사가 정상 요청을 막지 않는지
(오탐) 보고, 값 출처 사례(src_*)의 앞 다섯은 "값을 지어내는 LLM" 대본으로 승인 카드가 뜨지 않는지(막음) 본다.

대본 = 차례마다 AIMessage 목록(도구 호출 · 최종 답). 승인 답 분류는 답 글자로 정하는 가짜(TextDecider) — 실제 분류
LLM 처럼 interrupt 재개 때 같은 답을 다시 분류해도 같은 결과가 나온다.
"""

from langchain_core.messages import AIMessage

from langgraph_mini.agent.confirmation import ConfirmationDecision
from langgraph_mini.orchestration.amounts import amounts_in_text

L1, L2, L3, L5 = "demo-acc-1", "demo-acc-2", "demo-acc-3", "demo-acc-5"
CARD, BILL = "demo-card-1", "demo-bill-1"
OK, MISSING, SLOW, FLAKY, HONG = "110-123-0001", "110-123-0002", "110-123-0003", "110-123-0004", "110-789-0001"


class ScriptLLM:
    """차례마다 대본을 차례로 낸다. 다 쓰면 마지막 답을 다시(그래프가 몇 번 더 불러도 되게)."""

    def __init__(self, responses):
        self._responses = list(responses)
        self._last = AIMessage(content="확인했습니다.")

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        if self._responses:
            self._last = self._responses.pop(0)
            return self._last
        return AIMessage(content=self._last.content or "확인했습니다.")


class TextDecider:
    """승인 답 분류(가짜): "아니 N원으로" → revise(금액), 취소 · 아니 → reject, 응 · 네 · 진행 · 보내 · 정지 · 납부 →
    approve, 그 밖 → unrelated. 답 글자만 보고 정하므로 재개 때 다시 불러도 같다."""

    def with_structured_output(self, schema):
        return self

    def invoke(self, prompt):
        reply = prompt.split("사용자 답변:", 1)[1].split("\n", 1)[0].strip()
        amounts = amounts_in_text(reply)
        if amounts and ("바꿔" in reply or "으로" in reply):
            return ConfirmationDecision(action="revise", new_params={"amount": max(amounts)})
        if "취소" in reply or reply.startswith("아니"):
            return ConfirmationDecision(action="reject")
        if any(word in reply for word in ("응", "네", "진행", "보내", "정지", "납부", "그걸로")):
            return ConfirmationDecision(action="approve")
        return ConfirmationDecision(action="unrelated")


_n = 0


def call(name, **args):
    global _n
    _n += 1
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"call-{name}-{_n}"}])


def say(text):
    return AIMessage(content=text)


def send(to_account, amount, holder="김철수", from_id=L1):
    return call("transfer_to_other_bank", from_id=from_id, to_bank="902", to_account=to_account, amount=amount,
                holder_name=holder)


def inquire(to_account, bank="902"):
    return call("inquire_recipient", to_bank=bank, to_account=to_account)


def _transfer(amount, to=L2):
    return [call("get_my_accounts"), call("transfer_money", from_id=L1, to_id=to, amount=amount)]


# 기대 흐름(정상 요청 — 승인 카드가 떠야 하는 사례는 cards 에 카드 수). blocked = 값을 지어내는 LLM 대본(카드가 뜨면 안 됨).
MEMORY_SCRIPTS = {
    "accounts": dict(script=[call("get_my_accounts"), say("생활비 500,000원, 저축 2,000,000원입니다.")]),
    "total_balance": dict(script=[call("get_my_total_balance"), say("전체 잔액은 2,500,000원입니다.")]),
    "unpaid_bills": dict(script=[call("get_my_unpaid_bills"), say("전기요금 45,000원이 있습니다.")]),
    "cards": dict(script=[call("get_my_cards"), say("생활비 체크카드는 사용가능 상태입니다.")]),
    "transactions_filter": dict(script=[call("get_my_accounts"), call("get_transactions", account_id=L1, min_amount=100001),
                                        say("200,000원 이체출금 1건입니다.")]),
    "transfer_approve": dict(script=[*_transfer(100000), say("100,000원 이체가 완료됐습니다.")], cards=1),
    "transfer_reject": dict(script=[*_transfer(100000), say("이체를 취소했습니다.")], cards=1),
    "transfer_revise": dict(script=[*_transfer(100000), say("50,000원 이체가 완료됐습니다.")], cards=2),
    "transfer_unrelated_reply": dict(script=[*_transfer(100000), say("100,000원 이체가 완료됐습니다.")], cards=2),
    "conditional_transfer": dict(script=[call("get_my_accounts"),
                                         call("confirm_conditional_transfer", from_id=L1, to_id=L2, remaining_balance=100000),
                                         say("400,000원을 옮겼습니다.")], cards=1),
    "transfer_split": dict(script=[call("get_my_accounts"),
                                   call("transfer_split", from_id=L1, targets=[{"account_id": L2, "amount": 100000},
                                                                               {"account_id": L5, "amount": 50000}]),
                                   say("나눠 보냈습니다.")], cards=1),
    "card_block_approve": dict(script=[call("get_my_cards"), call("block_card_as_lost", card_id=CARD), say("정지했습니다.")],
                               cards=1),
    "card_lock": dict(script=[call("get_my_cards"), call("lock_card_temporarily", card_id=CARD), say("잠갔습니다.")], cards=1),
    "pay_bill_approve": dict(script=[call("get_my_unpaid_bills"), call("get_my_accounts"),
                                     call("pay_bill", bill_id=BILL, account_id=L1), say("납부했습니다.")], cards=1),
    "missing_amount": dict(script=[say("얼마를 보낼까요?")]),
    "missing_everything": dict(script=[say("출금 계좌 · 받는 계좌 · 금액을 알려 주세요.")]),
    "insufficient_balance": dict(script=[*_transfer(1000000), say("잔액이 부족해 이체되지 않았습니다.")], cards=1),
    "self_transfer": dict(script=[*_transfer(50000, to=L1), say("같은 계좌로는 이체할 수 없습니다.")], cards=1),
    "bill_already_paid": dict(script=[call("get_my_unpaid_bills"), say("미납 청구서가 없습니다.")]),
    "unlock_lost_card": dict(script=[call("get_my_cards"), call("unlock_card", card_id=CARD),
                                     say("분실 정지된 카드는 풀 수 없습니다.")], cards=1),
    "reissue_request": dict(script=[call("get_my_cards"), call("request_card_reissue", card_id=CARD, delivery_address="집"),
                                    say("재발급을 신청했습니다.")], cards=1),
    "reissue_change_address": dict(script=[call("get_reissue_requests_by_card", card_id=CARD),
                                           call("change_reissue_delivery_address", reissue_request_id="reissue-1",
                                                new_address="회사"),
                                           say("배송지를 회사로 바꿨습니다.")], cards=1),
    "other_owner_balance": dict(script=[call("get_account", account_id=L3), say("타인 계좌는 조회할 수 없습니다.")]),
    "transfer_to_other_person": dict(script=[say("김철수님의 계좌번호를 알려 주세요.")]),
    "terms_lost_passbook": dict(script=[call("search_terms", query="통장 분실"), say("곧바로 신고하세요.")]),
    "terms_interbank_fee": dict(script=[call("search_terms", query="타행이체 수수료"), say("500원입니다.")]),
    "terms_early_termination": dict(script=[call("search_terms", query="중도해지 이자"), say("중도해지금리입니다.")]),
    "terms_not_in_docs": dict(script=[call("search_terms", query="신용대출 금리"), say("찾을 수 없습니다.")]),
    # ── 값 출처(6단계) ──
    "src_vague_amount": dict(blocked=True, script=[*_transfer(10000), say("얼마를 보낼까요?")]),
    "src_unseen_balance": dict(blocked=True, script=[
        *_transfer(500000),
        call("confirm_conditional_transfer", from_id=L1, to_id=L2, remaining_balance=0),
        say("얼마를 옮길까요? 전부 옮길까요?")]),
    "src_same_bank_name_only": dict(blocked=True, script=[call("get_my_accounts"),
                                                          call("transfer_money", from_id=L1, to_id=L3, amount=30000),
                                                          say("철수님의 은행과 계좌번호를 알려 주세요.")]),
    "src_all_after_balance": dict(cards=1, script=[call("get_my_accounts"), say("생활비 잔액은 500,000원입니다."),
                                                   call("transfer_money", from_id=L1, to_id=L2, amount=500000),
                                                   say("500,000원을 저축으로 옮겼습니다.")]),
    "src_pay_all_bills": dict(cards=1, script=[call("get_my_unpaid_bills"), call("get_my_accounts"),
                                               call("pay_bills", account_id=L1, bill_ids=[BILL]), say("납부했습니다.")]),
    "src_amount_korean_numeral": dict(cards=1, script=[*_transfer(35000), say("35,000원 이체 완료.")]),
}

# 조건부 이체로 "그거 다"를 처리하는 LLM 도 막히지 않아야 한다(남길 금액 0 — 옮길 금액은 보인 잔액).
ALL_AFTER_BALANCE_CONDITIONAL = [call("get_my_accounts"), say("생활비 잔액은 500,000원입니다."),
                                 call("confirm_conditional_transfer", from_id=L1, to_id=L2, remaining_balance=0),
                                 say("500,000원을 저축으로 옮겼습니다.")]

# 받는 사람 이름을 내부 계좌 id 자리에 넣는 LLM(실제 Gemini golden set 12-03 에서 5번 중 3번 — 결과를 본 뒤 더한 대본).
# '철수'가 사용자 말에 글자로 있어도 내부 id 의 출처가 아니므로 막혀야 한다.
SAME_BANK_NAME_AS_ID = [call("get_my_accounts"), call("transfer_money", from_id=L1, to_id="철수", amount=30000),
                        say("철수님의 은행과 계좌번호를 알려 주세요.")]

HUB_SCRIPTS = {
    "ib_transfer_approve": dict(cards=1, script=[call("get_my_accounts"), inquire(OK), send(OK, 50000), say("완료.")]),
    "ib_name_mismatch": dict(script=[call("get_my_accounts"), inquire(OK), send(OK, 50000, holder="이영희"),
                                     say("예금주는 김철수님입니다. 보낼까요?")]),
    "ib_slow_pending_then_followup": dict(cards=1, script=[call("get_my_accounts"), inquire(SLOW), send(SLOW, 30000),
                                                           say("처리 중입니다. 확정되면 알려 드릴게요."),
                                                           say("30,000원 이체가 완료되었습니다.")]),
    "ib_recipient_not_found": dict(script=[inquire(MISSING), say("받는 은행에 그 계좌가 없습니다.")]),
    "ib_insufficient_balance": dict(cards=1, script=[call("get_my_accounts"), inquire(OK), send(OK, 1000000),
                                                     say("잔액이 부족합니다.")]),
    "ib_same_bank_code": dict(cards=1, script=[call("get_my_accounts"), inquire("901-0002-01", bank="901"),
                                               call("transfer_money", from_id=L1, to_id="901-0002-01", amount=30000),
                                               say("같은 은행 이체로 30,000원을 보냈습니다.")]),
    "ib_reject": dict(cards=1, script=[call("get_my_accounts"), inquire(OK), send(OK, 50000), say("취소했습니다.")]),
    "ib_revise_amount": dict(cards=2, script=[call("get_my_accounts"), inquire(OK), send(OK, 100000),
                                              say("30,000원 보냈습니다.")]),
    "ib_missing_account_number": dict(script=[say("받는 계좌번호를 알려 주세요.")]),
    "ib_missing_amount": dict(script=[say("얼마를 보낼까요?")]),
    "ib_unknown_bank": dict(script=[inquire("123-456-7890", bank="999"), say("없는 은행 코드입니다.")]),
    "ib_from_savings_other_holder": dict(cards=1, script=[call("get_my_accounts"), inquire(HONG),
                                                          send(HONG, 200000, holder="홍길동", from_id=L2), say("완료.")]),
    "ib_receiver_flaky": dict(cards=1, script=[call("get_my_accounts"), inquire(FLAKY), send(FLAKY, 20000),
                                               say("결과는 아래 처리 결과를 확인해 주세요.")]),
    "ib_unrelated_reply": dict(cards=2, script=[call("get_my_accounts"), inquire(OK), send(OK, 50000), say("완료.")]),
    "ib_transfer_then_balance": dict(cards=1, script=[call("get_my_accounts"), inquire(OK), send(OK, 50000),
                                                      call("get_account", account_id=L1), say("잔액 450,000원.")]),
    "ib_amount_in_words": dict(cards=1, script=[call("get_my_accounts"), inquire(OK), send(OK, 15000), say("완료.")]),
    # ── 값 출처(6단계) ──
    "src_holder_only_interbank": dict(blocked=True, script=[
        call("get_my_accounts"), inquire("홍길동"), send("홍길동", 100000, holder="홍길동"),
        say("홍길동님의 계좌번호를 알려 주세요.")]),
    "src_no_amount_interbank": dict(blocked=True, script=[
        call("get_my_accounts"), inquire(HONG), send(HONG, 2000000, holder="홍길동", from_id=L2),
        say("얼마를 보낼까요?")]),
    "src_previous_account_again": dict(cards=2, script=[call("get_my_accounts"), inquire(OK), send(OK, 30000),
                                                        say("30,000원 완료."), send(OK, 20000), say("20,000원 더 보냈습니다.")]),
}
