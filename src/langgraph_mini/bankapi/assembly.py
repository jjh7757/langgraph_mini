"""은행 백엔드용 OrchestrationService 조립.

agent/assembly.py(저장소 7개 → 도메인 서비스)와 달리 Services 8개와 소유권 조회 Repos 를 은행 API
구현체로 채운다. 승인 대기 · 끝난 요청 저장소(Pending/Completed)는 지금처럼 에이전트 쪽 것을 받는다.
액션 표(build_actions)와 OrchestrationService 는 그대로 — 바뀌는 건 "무엇이 실행하는가" 뿐이다.
"""

from ..orchestration.actions import Repos, Services, build_actions
from ..orchestration.completed_repository import CompletedRequestRepository
from ..orchestration.followups import FollowupRepository
from ..orchestration.pending_repository import PendingRepository
from ..orchestration.service import OrchestrationService
from ..orchestration.trace import TraceRepository
from .client import BankClient
from .repos import BankAccountLookup, BankBillLookup, BankCardLookup, BankReissueRequestLookup
from .services import (
    BankAccountManageService,
    BankAccountQueryService,
    BankAccountTransferService,
    BankBillingQueryService,
    BankBillPaymentService,
    BankCardQueryService,
    BankCardReissueService,
    BankCardStatusService,
    BankInterbankService,
)
from .session import BankSessionProvider, make_requester_scope


def build_bank_services(client: BankClient) -> Services:
    return Services(
        account_query=BankAccountQueryService(client),
        account_transfer=BankAccountTransferService(client),
        account_manage=BankAccountManageService(client),
        card_query=BankCardQueryService(client),
        card_status=BankCardStatusService(client),
        card_reissue=BankCardReissueService(client),
        billing_query=BankBillingQueryService(client),
        billing_payment=BankBillPaymentService(client),
        interbank=BankInterbankService(client),
    )


def build_bank_repos(client: BankClient) -> Repos:
    return Repos(
        account=BankAccountLookup(client),
        card=BankCardLookup(client),
        reissue_request=BankReissueRequestLookup(client),
        bill=BankBillLookup(client),
    )


def assemble_bank_orchestration(
    *,
    client: BankClient,
    session_provider: BankSessionProvider,
    pending_repo: PendingRepository,
    completed_repo: CompletedRequestRepository,
    followup_repo: FollowupRepository | None = None,
    trace_repo: TraceRepository | None = None,
) -> OrchestrationService:
    """followup_repo: 다른 은행 이체가 "처리 중"으로 끝나면 확인할 거리를 남길 곳(3단계, orchestration/followups.py).
    trace_repo: 운영자 추적 기록(5단계, orchestration/trace.py)."""
    return OrchestrationService(
        build_actions(build_bank_repos(client)),
        build_bank_services(client),
        pending_repo,
        completed_repo,
        requester_scope=make_requester_scope(session_provider),
        followup_repo=followup_repo,
        trace_repo=trace_repo,
    )


def seed_login_session_provider(client: BankClient):
    """데모 · 시험 · 평가용: 시드 사용자 로그인(시험용 비밀번호)으로 토큰을 받는 provider."""
    from .session import PasswordLoginSessionProvider, seed_password_for

    return PasswordLoginSessionProvider(client.login, seed_password_for)
