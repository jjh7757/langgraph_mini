"""OrchestrationService를 실제 구현체(JSON 파일, 또는 Postgres/Redis)로 조립.

여기서는 실행 시 실제로 쓸 리포지토리(JSON 파일, 또는 Postgres/Redis)를 골라 assembly.py의
assemble_orchestration()에 넘길 뿐이다 — "서비스가 어떤 저장소를 필요로 하는가"는 그 함수 한 곳만
안다. 테스트와 평가(evals)도 같은 함수에 Memory 구현체를 넘겨 조립하므로, 배포와 테스트의 조립
방식이 어긋나지 않는다. 그래프가 이 함수를 프로세스 시작 시 한 번 호출해서 만든
OrchestrationService를 tool들에 물린다.
"""

import os
from pathlib import Path

import redis

from ..account.repository_json import JsonAccountRepository
from ..account.repository_sql import SqlAccountRepository
from ..account.transaction_repository_json import JsonTransactionRepository
from ..account.transaction_repository_sql import SqlTransactionRepository
from ..billing.repository_json import JsonBillRepository
from ..billing.repository_sql import SqlBillRepository
from ..card.repository_json import JsonCardRepository
from ..card.repository_sql import SqlCardRepository
from ..card.reissue_request_repository_json import JsonReissueRequestRepository
from ..card.reissue_request_repository_sql import SqlReissueRequestRepository
from ..orchestration.completed_repository import CompletedRequestRepository
from ..orchestration.completed_repository_json import JsonCompletedRequestRepository
from ..orchestration.completed_repository_sql import SqlCompletedRequestRepository
from ..orchestration.followups import FollowupRepository, FollowupService, JsonFollowupRepository
from ..orchestration.pending_repository import PendingRepository
from ..orchestration.pending_repository_json import JsonPendingRepository
from ..orchestration.pending_repository_redis import RedisPendingRepository
from ..orchestration.service import OrchestrationService
from ..orchestration.trace import JsonTraceRepository, TraceRepository
from .assembly import assemble_orchestration


def build_orchestration(data_dir: str | Path = "data") -> OrchestrationService:
    data_dir = Path(data_dir)

    return assemble_orchestration(
        account_repo=JsonAccountRepository(data_dir / "accounts.json"),
        transaction_repo=JsonTransactionRepository(data_dir / "transactions.json"),
        card_repo=JsonCardRepository(data_dir / "cards.json"),
        reissue_repo=JsonReissueRequestRepository(data_dir / "reissue_requests.json"),
        bill_repo=JsonBillRepository(data_dir / "bills.json"),
        pending_repo=JsonPendingRepository(data_dir / "pending_requests.json"),
        completed_repo=JsonCompletedRequestRepository(data_dir / "completed_requests.json"),
    )


def build_orchestration_sql(redis_client: redis.Redis) -> OrchestrationService:
    """AWS 배포용 조립 — Postgres(Sql*Repository) + Redis(승인 대기 전용).

    build_orchestration()과 달리 커넥션 풀을 인자로 받지 않는다: Sql*Repository는 생성자
    없이 만들어지고 호출 시점에 db.postgres.current_connection()으로 "현재 요청의 트랜잭션"을
    찾아 쓰므로, 이 함수는 그래프와 함께 프로세스 시작 시 딱 한 번만 호출하면 된다 —
    api/app.py 참고. 왜 이렇게 나눴는지(그래프는 프로세스 전체에서 하나여야 InMemorySaver
    체크포인터가 대화 턴 사이에 유지되고, DB 쓰기는 요청 하나 단위로 트랜잭션이 걸려야 함)는
    db/postgres.py의 모듈 docstring 참고.
    """
    return assemble_orchestration(
        account_repo=SqlAccountRepository(),
        transaction_repo=SqlTransactionRepository(),
        card_repo=SqlCardRepository(),
        reissue_repo=SqlReissueRequestRepository(),
        bill_repo=SqlBillRepository(),
        pending_repo=RedisPendingRepository(redis_client),
        completed_repo=SqlCompletedRequestRepository(),
    )


BACKEND_ENV = "LANGGRAPH_MINI_BACKEND"
BANK_BASE_URL_ENV = "BANK_BASE_URL"


def bank_base_url_from_env() -> str | None:
    """LANGGRAPH_MINI_BACKEND=bank 이면 BANK_BASE_URL 을 돌려준다(없으면 오류). 아니면 None — CLI · 웹은
    None 이면 지금처럼 JSON · SQL 경로를 쓴다(기본값)."""
    backend = os.environ.get(BACKEND_ENV, "").strip().lower()
    if backend in ("", "local", "memory", "json", "sql"):
        return None
    if backend != "bank":
        raise ValueError(f"{BACKEND_ENV}={backend!r} 는 모르는 값입니다(bank 또는 비워 둠).")
    base_url = os.environ.get(BANK_BASE_URL_ENV, "").strip()
    if not base_url:
        raise ValueError(f"{BACKEND_ENV}=bank 이면 {BANK_BASE_URL_ENV}(예: http://127.0.0.1:8001)가 필요합니다.")
    return base_url


def build_orchestration_bank(
    base_url: str,
    session_provider=None,
    *,
    pending_repo: PendingRepository | None = None,
    completed_repo: CompletedRequestRepository | None = None,
    followup_repo: FollowupRepository | None = None,
    trace_repo: TraceRepository | None = None,
    data_dir: str | Path = "data",
    transport=None,
) -> OrchestrationService:
    """은행 백엔드 조립 — 조회 · 실행은 은행 A 서버 HTTP API(bankapi), 승인 대기 · 끝난 요청 저장소는
    에이전트 쪽(기본 data_dir 의 JSON 파일, 웹은 Redis · Postgres 를 넘김).

    session_provider: requester_id → 은행 JWT(bankapi.session.BankSessionProvider). 생략하면 시드 사용자
    로그인(시험용 비밀번호 — 데모 · 시험 · 평가용)으로 받는다. transport 는 시험에서 httpx 전송층을 바꿀 때.
    followup_repo: 다른 은행 이체가 "처리 중"으로 끝나면 확인할 거리를 남길 곳(3단계). 생략하면 data_dir 의
    followups.json(CLI). 웹은 Redis 것을 넘긴다. 후속 메시지는 build_followups(orchestration) 로 확인한다.
    trace_repo: 운영자 추적 기록(5단계). 생략하면 data_dir 의 trace.json(CLI), 웹은 Redis 것을 넘긴다.
    """
    from ..bankapi.assembly import assemble_bank_orchestration, seed_login_session_provider
    from ..bankapi.client import BankClient

    data_dir = Path(data_dir)
    client = BankClient(base_url, transport=transport)
    return assemble_bank_orchestration(
        client=client,
        session_provider=session_provider or seed_login_session_provider(client),
        pending_repo=pending_repo or JsonPendingRepository(data_dir / "pending_requests.json"),
        completed_repo=completed_repo or JsonCompletedRequestRepository(data_dir / "completed_requests.json"),
        followup_repo=followup_repo or JsonFollowupRepository(data_dir / "followups.json"),
        trace_repo=trace_repo or JsonTraceRepository(data_dir / "trace.json"),
    )


def build_followups(orchestration: OrchestrationService) -> FollowupService | None:
    """후속 메시지 확인기(3단계). 확인 거리 저장소가 없는 조립(메모리 · JSON · SQL 백엔드)이면 None."""
    repo = orchestration.followup_repository
    return None if repo is None else FollowupService(orchestration, repo)
