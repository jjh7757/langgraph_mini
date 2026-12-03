"""에이전트 쪽 부품 — 실제 OrchestrationService · bankapi · 그래프에 가짜 LLM 을 끼운다(LLM 호출 없음).

- FakeLLM: 정해진 tool call 을 차례로 내고, 다 쓰면 짧은 최종 답(그래프가 몇 번 더 불러도 됨 — 동시 재실행).
- ScriptedConfirmation: 승인 답 분류 자리(승인 · 거절 · 무관). 장애 2 는 여기서 "에이전트가 죽음"을 일으킨다.
- KeyLogTransport: 은행으로 가는 모든 HTTP 요청의 Idempotency-Key 를 기록한다(시험 오라클이 은행 장부의 키 →
  Orchestration request_id 로 되짚는 근거). 설계를 뺀 판(D1 뺌)에서는 여기서 키를 요청마다 새 무작위 값으로 바꾼다.
- AblatedOrchestration: 설계를 뺀 판의 D2 · D3 를 실험 코드 안에서 바꿔 끼운 것(제품 코드에 스위치 없음).
"""

import threading
import uuid
from dataclasses import dataclass, field, replace

import httpx
from langchain_core.messages import AIMessage

from langgraph_mini.bankapi.assembly import build_bank_repos, build_bank_services
from langgraph_mini.bankapi.client import BankClient
from langgraph_mini.bankapi.session import make_requester_scope
from langgraph_mini.orchestration.actions import build_actions
from langgraph_mini.orchestration.call_context import current_request_id
from langgraph_mini.orchestration.domain import ActionResult, PendingStatus
from langgraph_mini.orchestration.service import OrchestrationService

DEMO_USER = "demo-user"


class AgentCrash(BaseException):
    """에이전트 프로세스가 죽음(흉내). Exception 이 아니라서 Orchestration · LangGraph 의 넓은 except 에 잡히지 않고
    그대로 빠져나간다 — 진짜로 프로세스가 끝난 것처럼 그 뒤의 저장이 일어나지 않는다."""


class FakeLLM:
    def __init__(self, responses, final_text: str = "처리 결과를 확인했습니다."):
        self._responses = list(responses)
        self._final = final_text
        self._lock = threading.Lock()

    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        with self._lock:
            if self._responses:
                return self._responses.pop(0)
        return AIMessage(content=self._final)


class ScriptedConfirmation:
    """승인 답 분류. decisions 를 차례로 쓰고 다 쓰면 approve. on_decide(reply) 가 있으면 분류 전에 부른다(장애 주입)."""

    def __init__(self, decisions=(), on_decide=None):
        self._decisions = list(decisions)
        self._on_decide = on_decide
        self._lock = threading.Lock()

    def with_structured_output(self, schema):
        return self

    def invoke(self, prompt):
        from langgraph_mini.agent.confirmation import ConfirmationDecision

        if self._on_decide is not None:
            self._on_decide(prompt)
        with self._lock:
            action = self._decisions.pop(0) if self._decisions else "approve"
        return ConfirmationDecision(action=action)


@dataclass
class KeyLog:
    """은행이 받은 키(bank_key) → 에이전트가 정한 키(agent_key) · 그때의 Orchestration request_id."""

    entries: dict[str, dict] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, bank_key: str, agent_key: str, request_id: str | None, method: str, path: str) -> None:
        with self.lock:
            self.entries[bank_key] = {"agent_key": agent_key, "request_id": request_id, "method": method, "path": path}

    def request_of(self, bank_key: str) -> str | None:
        with self.lock:
            entry = self.entries.get(bank_key)
        return entry["request_id"] if entry else None


class KeyLogTransport(httpx.HTTPTransport):
    """randomize=True 면 D1 뺌: 은행 호출마다(재시도 포함) 새 무작위 Idempotency-Key."""

    def __init__(self, log: KeyLog, *, randomize: bool) -> None:
        super().__init__()
        self._log, self._randomize = log, randomize

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        key = request.headers.get("Idempotency-Key")
        if key:
            sent = uuid.uuid4().hex if self._randomize else key
            if self._randomize:
                request.headers["Idempotency-Key"] = sent
            self._log.add(sent, key, current_request_id() or key.split(":", 1)[0], request.method, request.url.path)
        return super().handle_request(request)


class AblatedOrchestration(OrchestrationService):
    """설계를 뺀 판.
    - D3 뺌: 같은 request_id 로 다른 params 가 와도 검사하지 않고(처음 것 그대로), 실행 직전 승인 해시도 보지 않는다.
    - D2 뺌: 결과를 성공 · 실패 둘로만 — 처리 중(PENDING)을 성공으로 보고하고 끝난 요청 기록도 완료로 둔다.
      보낸 뒤 답을 못 받으면(OutcomeUnknownError — 6단계의 모든 실행형 공통 경로) 실패로 둔다.
      (후속 확인 저장소도 주지 않는다 — 처리 중이라는 개념이 없으므로.)"""

    @staticmethod
    def _ensure_same_proposal(request, proposed_hash):  # noqa: D401 — D3 뺌
        return None

    def _outcome_unknown(self, request, exc) -> ActionResult:  # D2 뺌(6단계 공통 경로): 결과를 모르면 실패
        request.status = PendingStatus.FAILED
        return ActionResult(success=False, error_type=type(exc).__name__, error_message=str(exc))

    def approve(self, request_id: str) -> ActionResult:
        request = self._pending_repo.find_by_id(request_id)
        if request.status is PendingStatus.PENDING and request.params_hash is not None:
            request.params_hash = None  # approve() 는 None 이면 해시 검사를 건너뛴다(D3 뺌)
            self._pending_repo.save(request)
        result = super().approve(request_id)
        if result.pending:  # D2 뺌: 처리 중 → 성공
            result = ActionResult(success=True, value=result.value)
            done = self._completed_repo.find_by_request_id(request_id)
            if done is not None:
                done.status, done.result = PendingStatus.EXECUTED, result
                self._completed_repo.save(done)
                self._pending_repo.save(done)
        return result


class Agent:
    """은행 URL 하나에 붙은 에이전트 쪽 공용 부품(클라이언트 · 로그인 · 키 기록). 반복마다 저장소 · Orchestration 은 새로."""

    def __init__(self, base_url: str, variant: str, key_log: KeyLog) -> None:
        from langgraph_mini.bankapi.assembly import seed_login_session_provider

        self.variant = variant
        self.client = BankClient(base_url, transport=KeyLogTransport(key_log, randomize=variant == "ablated"))
        self.provider = seed_login_session_provider(self.client)

    def services(self):
        services = build_bank_services(self.client)
        if self.variant == "ablated":
            from .ablated_parts import two_state_interbank

            services = replace(services, interbank=two_state_interbank(self.client))
        return services

    def orchestration(self, pending_repo, completed_repo, followup_repo=None, *, services=None) -> OrchestrationService:
        cls = AblatedOrchestration if self.variant == "ablated" else OrchestrationService
        return cls(
            build_actions(build_bank_repos(self.client)),
            services or self.services(),
            pending_repo,
            completed_repo,
            requester_scope=make_requester_scope(self.provider),
            followup_repo=followup_repo if self.variant == "safe" else None,
        )
