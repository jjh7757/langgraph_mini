"""설계를 뺀 판(D2 뺌)의 에이전트 쪽 부품 — 제품 코드는 그대로 두고 실험 코드 안에서 하위 클래스로 바꿔 끼운다.

D2 가 있으면 은행 호출이 끊겨 결과를 모를 때(연결 오류 · 5xx 가 재시도 끝까지) 다른 은행 이체를 "처리 중"으로 둔다
(BankInterbankService._outcome_unknown). 결과를 성공 · 실패 둘로만 받는 판에서는 그것을 실패로 보고한다(예외 그대로).
"""

from langgraph_mini.bankapi.services import BankInterbankService


class TwoStateInterbankService(BankInterbankService):
    def _outcome_unknown(self, exc, **_):  # D2 뺌: 모르면 실패
        raise exc


def two_state_interbank(client) -> BankInterbankService:
    return TwoStateInterbankService(client)
