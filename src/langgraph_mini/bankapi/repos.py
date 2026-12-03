"""소유권 사전 검사(orchestration/ownership.py)가 쓰는 Repos 자리를 채우는 읽기 전용 저장소 어댑터.

ownership.py 는 find_by_id 로 owner_id(또는 card → account)를 따라가 요청자와 비교한다. 은행은 남의
리소스를 403(→ NotOwnerError), 없는 리소스를 404(→ 해당 NotFound)로 막으므로, 이 어댑터는 요청자
토큰으로 조회만 하고 받은 것은 요청자 소유로 돌려준다. 최종 판단은 은행이 실행 때 다시 한다(D4) —
여기 검사는 사용자에게 승인 카드를 띄우기 전의 빠른 거절일 뿐.

save 등 쓰기는 없다(호출되면 NotImplementedError) — 쓰기는 services.py 의 은행 호출로만.
"""

from ..account.domain import Account
from ..billing.domain import Bill
from ..card.domain import Card, ReissueRequest
from . import mapping
from .client import BankClient
from .session import current_credentials


class _ReadOnly:
    def save(self, *_args, **_kwargs) -> None:
        raise NotImplementedError("은행 백엔드의 소유권 조회용 저장소는 읽기 전용입니다.")


class BankAccountLookup(_ReadOnly):
    def __init__(self, client: BankClient) -> None:
        self._client = client

    def find_by_id(self, account_id: str) -> Account:
        data = self._client.get(f"/v1/accounts/{account_id}")
        return mapping.to_account(data, current_credentials().user_id)


class BankCardLookup(_ReadOnly):
    def __init__(self, client: BankClient) -> None:
        self._client = client

    def find_by_id(self, card_id: str) -> Card:
        return mapping.to_card(self._client.get(f"/v1/cards/{card_id}"))


class BankReissueRequestLookup(_ReadOnly):
    def __init__(self, client: BankClient) -> None:
        self._client = client

    def find_by_id(self, request_id: str) -> ReissueRequest:
        return mapping.to_reissue_request(self._client.get(f"/v1/reissue-requests/{request_id}"))


class BankBillLookup(_ReadOnly):
    def __init__(self, client: BankClient) -> None:
        self._client = client

    def find_by_id(self, bill_id: str) -> Bill:
        data = self._client.get(f"/v1/bills/{bill_id}")
        return mapping.to_bill(data, current_credentials().user_id)
