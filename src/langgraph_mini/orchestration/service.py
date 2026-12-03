"""OrchestrationService — 소유권 검증/멱등성(request_id)/예외→구조화 결과 변환 +
승인·되묻기·복구 흐름을 전담. 도메인 서비스는 이 중 아무것도 모른다.

자연어 해석(추가 질문, 대화 대상 확인, "응"/"취소" 매핑)은 전부 Agent 몫 — Orchestration은
항상 이미 해석된 action 문자열/params dict/request_id만 받는다 (오케스트레이션_설계.md
10절 "Agent와의 경계" 참고).
"""

import contextlib
import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import datetime

from .actions import ActionSpec, Services
from .call_context import bind_request_id
from .completed_repository import CompletedRequestRepository
from .domain import (
    ActionNotRegisteredError,
    ActionResult,
    ApprovalMismatchError,
    IdempotencyConflictError,
    InProgress,
    MissingParamsError,
    OutcomeUnknownError,
    PendingRequest,
    PendingRequestNotFoundError,
    PendingRequestNotPendingError,
    PendingStatus,
    RECHECK_ACTION,
    Rechecked,
    ResultStatus,
)
from .followups import Followup, FollowupRepository
from .params_hash import compute_params_hash
from .pending_repository import PendingRepository
from .provenance import Evidence, UnsourcedValueError, check as check_provenance
from .trace import TraceRepository, now_iso, plain

logger = logging.getLogger(__name__)

# requester_id 를 받아 "이 블록 안의 도메인 호출은 그 사용자로" 를 거는 컨텍스트 매니저를 만드는 함수.
RequesterScope = Callable[[str], AbstractContextManager]


def _no_scope(requester_id: str) -> AbstractContextManager:
    return contextlib.nullcontext()


class OrchestrationService:
    def __init__(
        self,
        actions: dict[str, ActionSpec],
        services: Services,
        pending_repo: PendingRepository,
        completed_repo: CompletedRequestRepository,
        *,
        requester_scope: RequesterScope | None = None,
        followup_repo: FollowupRepository | None = None,
        trace_repo: TraceRepository | None = None,
    ) -> None:
        """requester_scope: 소유권 검사 · 실행(도메인 서비스 호출)을 감쌀 "요청자 범위". 메모리 · JSON ·
        SQL 백엔드는 필요 없어 생략(아무것도 안 함). 은행 백엔드는 그 요청자의 은행 토큰을 contextvar 에
        거는 함수를 넘긴다(bankapi/session.py) — Services 는 프로세스에 하나라 호출마다 누가 부르는지
        모르므로, requester 를 아는 이 클래스의 입구(query · propose · revise · approve)에서 건다.
        approve 는 저장된 request.requester_id(제안한 사람)로 건다.

        followup_repo: 실행 결과가 "처리 중"(도메인 서비스가 InProgress 를 돌려줌 — 다른 은행 이체)이면 확인할
        거리를 남길 저장소(orchestration/followups.py). 생략하면 남기지 않는다(결과는 그대로 PENDING).

        trace_repo: 운영자 추적 기록(5단계, orchestration/trace.py) — 제안 · 수정 · 답한 말 · 승인 · 결과 · 확정을
        request_id 별로 남긴다. 생략하면 남기지 않는다. 기록 실패는 실행을 막지 않는다(로그만)."""
        self._actions = actions
        self._services = services
        self._pending_repo = pending_repo
        self._completed_repo = completed_repo
        self._requester_scope = requester_scope or _no_scope
        self._followup_repo = followup_repo
        self._trace_repo = trace_repo

    def query(self, action: str, params: dict, requester_id: str):
        """조회형. 승인 없이 바로 실행.
        1) ACTIONS에서 spec 조회 (없으면 ActionNotRegisteredError)
        2) required_params 확인 (없으면 MissingParamsError)
        3) spec.verify_owner(params, requester_id) — 실패 시 NotOwnerError
        4) spec.execute(params, self._services) 결과 그대로 반환
        (조회는 재시도 비용이 없으니 멱등성/결과 저장 없음 — 예외도 그대로 전파)
        """
        spec = self._get_spec(action)
        self._check_required_params(action, spec, params)
        with self._requester_scope(requester_id):
            spec.verify_owner(params, requester_id)
            return spec.execute(params, self._services)

    def propose(
        self,
        action: str,
        params: dict,
        requester_id: str,
        thread_id: str,
        request_id: str,
        *,
        evidence: Evidence | None = None,
        labels: dict[str, str] | None = None,
    ) -> PendingRequest:
        """실행형 1단계 — 제안만, 아직 도메인 서비스 호출 안 함.
        1) completed_repo.find_by_request_id(request_id) — 있으면 그대로 반환 (멱등성:
           이미 끝난 요청은 다시 안 만듦)
        2) pending_repo에 같은 request_id가 이미 있으면(아직 미승인) 그것도 그대로 반환
           (재제안으로 덮어쓰지 않음 — LangGraph가 같은 노드를 다시 지날 수 있어서)
           1)·2) 모두 처음 제안과 action · params 가 같을 때만(proposed_params_hash 비교 — revise 로
           params 가 바뀌었어도 tool 재실행은 처음 인자 그대로 오므로 처음 제안과 비교한다).
           다르면 IdempotencyConflictError — 같은 키로 다른 내용을 조용히 넘기지 않는다.
        3) ACTIONS에서 spec 조회 (없으면 ActionNotRegisteredError)
        4) required_params 확인 (없으면 MissingParamsError — "불완전한 요청" 안전망)
        5) spec.verify_owner(params, requester_id) — 실패 시 NotOwnerError
           (여기서 막히면 PendingRequest 자체를 안 만듦)
        5-1) (6단계) evidence 를 주면 값 출처 검사(provenance.py) — 돈 · 받는 곳 값(spec.sourced)마다 이 대화의 사용자
           말 · 도구 결과에 출처가 있는지. 없으면 UnsourcedValueError(승인 카드를 만들지 않음 — LLM 이 사용자에게 묻게).
           에이전트(LLM 이 값을 고른 제안)는 늘 evidence 를 준다(agent/confirmation.py). 사람이 화면 칸에 직접 넣은 값
           (REST /api/*)은 출처가 사람 자신이라 주지 않는다. 이미 있는 요청(1 · 2)은 검사하지 않는다 — 처음 제안 때 봤다.
        6) 새 PendingRequest(status=PENDING, params_hash = proposed_params_hash) 만들어
           pending_repo에 save, 반환
        """
        proposed_hash = compute_params_hash(action, params)
        completed = self._completed_repo.find_by_request_id(request_id)
        if completed is not None:
            self._ensure_same_proposal(completed, proposed_hash)
            return completed

        existing_pending = self._find_pending_if_exists(request_id)
        if existing_pending is not None:
            self._ensure_same_proposal(existing_pending, proposed_hash)
            return existing_pending

        spec = self._get_spec(action)
        self._check_required_params(action, spec, params)
        with self._requester_scope(requester_id):
            spec.verify_owner(params, requester_id)
        if evidence is not None and spec.sourced is not None:
            problems = check_provenance(spec.sourced(params), evidence, self._own_account_check(requester_id))
            if problems:
                self.note_event(
                    request_id,
                    "unsourced",
                    thread_id=thread_id,
                    requester_id=requester_id,
                    action=action,
                    params=params,
                    problems=[p.text() for p in problems],
                )
                raise UnsourcedValueError(problems)

        request = PendingRequest(
            request_id=request_id,
            thread_id=thread_id,
            requester_id=requester_id,
            action=action,
            params=params,
            params_hash=proposed_hash,
            proposed_params_hash=proposed_hash,
            labels=dict(labels or {}),
        )
        self._pending_repo.save(request)
        self.note_event(
            request_id,
            "proposed",
            thread_id=thread_id,
            requester_id=requester_id,
            action=action,
            params=params,
            params_hash=proposed_hash,
        )
        return request

    def revise(
        self, request_id: str, new_params: dict, requester_id: str, *, evidence: Evidence | None = None
    ) -> PendingRequest:
        """승인 전 수정 ("아니, 5만 원만"). 새 요청을 만들지 않고 기존 것의 params만 바꿈.
        1) pending_repo.find_by_id(request_id) — 없으면 PendingRequestNotFoundError
        2) status != PENDING이면 PendingRequestNotPendingError (이미 끝난 건 못 고침)
        3) request.params를 new_params로 부분 병합(update) — 언급 안 된 필드는 유지
        4) spec.verify_owner(병합된 params, requester_id) 재검증 (대상 자체가 바뀔 수도 있음)
        4-1) (6단계) evidence(사용자가 고친 답을 더한 것)를 주면 바뀐 돈 · 받는 곳 값의 출처 검사 — 없으면
           UnsourcedValueError(요청은 그대로 — 바꾸지 않음)
        5) params_hash 갱신(proposed_params_hash 는 그대로), save 후 반환 — Agent가 이걸로 전체
           내용을 다시 보여주고 재승인 받음
        """
        request = self._pending_repo.find_by_id(request_id)
        if request.status is not PendingStatus.PENDING:
            raise PendingRequestNotPendingError(request_id)

        merged_params = {**request.params, **new_params}
        unchanged = merged_params == request.params  # interrupt 재개로 같은 수정이 다시 온 경우(추적에 또 남기지 않음)
        spec = self._get_spec(request.action)
        with self._requester_scope(requester_id):
            spec.verify_owner(merged_params, requester_id)
        if evidence is not None and spec.sourced is not None and not unchanged:
            before = _claimed(spec.sourced(request.params))
            changed = spec.sourced(merged_params)
            changed.amounts = [c for c in changed.amounts if c.alternatives not in before]
            changed.accounts = [c for c in changed.accounts if c.value not in before]
            changed.banks = [b for b in changed.banks if b[1] not in before]
            problems = check_provenance(changed, evidence, self._own_account_check(requester_id))
            if problems:
                self.note_event(request_id, "unsourced", params=merged_params, problems=[p.text() for p in problems])
                raise UnsourcedValueError(problems)

        request.params = merged_params
        request.params_hash = compute_params_hash(request.action, merged_params)
        self._pending_repo.save(request)
        if not unchanged:
            self.note_event(request_id, "revised", params=merged_params, params_hash=request.params_hash)
        return request

    def approve(self, request_id: str) -> ActionResult:
        """실행형 2단계 — 사용자가 승인한 뒤 실제로 실행.
        1) pending_repo.find_by_id(request_id) — 없으면 PendingRequestNotFoundError
        2) status != PENDING이면 PendingRequestNotPendingError
        2-1) 실행 직전 params_hash 를 다시 계산해 저장된 값과 다르면(승인 대기 중 params 가 바뀜)
           실행하지 않고 ApprovalMismatchError 로 구조화된 실패(status=FAILED)
        3) spec.execute(request.params, self._services) 호출 — 요청자 범위(request.requester_id)와
           현재 request_id(call_context — 은행 Idempotency-Key 의 근거) 안에서
           - 성공: ActionResult(success=True, value=결과), status=EXECUTED
           - 도메인 예외 발생: ActionResult(success=False, error_type=.., error_message=..),
             status=FAILED (도메인 예외 종류가 수십 가지라 여기서만 의도적으로 넓게 잡음 —
             "예외 → 구조화 결과 변환"이 Orchestration의 책임이라 다른 곳에선 안 함)
        4) request.result = 그 ActionResult, resolved_at 채워서 pending_repo.save +
           completed_repo.save (둘 다 저장 — Pending 쪽은 나중에 TTL로 사라지고,
           Completed 쪽이 영구 근거)
        5) ActionResult 반환
        """
        request = self._pending_repo.find_by_id(request_id)
        if request.status is not PendingStatus.PENDING:
            raise PendingRequestNotPendingError(request_id)

        spec = self._get_spec(request.action)
        current_hash = compute_params_hash(request.action, request.params)
        self.note_event(
            request_id,
            "approved",
            params=request.params,
            params_hash=request.params_hash,
            hash_matches=request.params_hash is None or current_hash == request.params_hash,
        )
        if request.params_hash is not None and current_hash != request.params_hash:
            mismatch = ApprovalMismatchError(request_id)
            result = ActionResult(
                success=False,
                error_type=type(mismatch).__name__,
                error_message="승인받은 내용과 실행할 내용이 달라 실행하지 않았습니다.",
            )
            request.status = PendingStatus.FAILED
        else:
            try:
                with bind_request_id(request.request_id), self._requester_scope(request.requester_id):
                    value = spec.execute(request.params, self._services)
            except OutcomeUnknownError as exc:
                # 6단계: 보냈는데 결과를 모름 — 실패로 단정하지 않고 처리 중(같은 키로 다시 물어 확정 — recheck)
                result = self._outcome_unknown(request, exc)
            except Exception as exc:  # noqa: BLE001 — 의도적으로 넓게 잡음(위 docstring 참고)
                result = ActionResult(
                    success=False, error_type=type(exc).__name__, error_message=str(exc)
                )
                request.status = PendingStatus.FAILED
            else:
                if isinstance(value, InProgress):
                    # 실행은 했지만 결과가 아직 확정되지 않음(D2) — 성공도 실패도 아닌 "처리 중"
                    result = ActionResult(success=False, value=value.value, status=ResultStatus.PENDING)
                    request.status = PendingStatus.PROCESSING
                    if self._followup_repo is not None:
                        self._followup_repo.save(
                            Followup(
                                request_id=request.request_id,
                                thread_id=request.thread_id,
                                requester_id=request.requester_id,
                                check_action=value.check_action,
                                check_params=value.check_params,
                            )
                        )
                else:
                    result = ActionResult(success=True, value=value)
                    request.status = PendingStatus.EXECUTED

        request.result = result
        request.resolved_at = datetime.now()
        self._pending_repo.save(request)
        self._completed_repo.save(request)
        self.note_event(request_id, "result", **_result_fields(result), request_status=request.status.value)
        return result

    def _outcome_unknown(self, request: PendingRequest, exc: Exception) -> ActionResult:
        """실행형 호출의 결과를 모를 때(OutcomeUnknownError, 6단계) — 처리 중(PROCESSING)으로 두고 후속 확인 거리(RECHECK_ACTION:
        같은 request_id 로 같은 실행을 다시 — 은행은 같은 Idempotency-Key 면 처음 결과를 돌려주고, 처음 요청이 은행에 닿지
        않았으면 그때 한 번 실행한다)를 남긴다. 액션마다 따로 두지 않는 공통 경로다(다른 은행 이체는 서비스가 먼저
        InProgress 로 바꿔 아래 InProgress 경로로 온다 — 4단계)."""
        request.status = PendingStatus.PROCESSING
        if self._followup_repo is not None:
            self._followup_repo.save(
                Followup(
                    request_id=request.request_id,
                    thread_id=request.thread_id,
                    requester_id=request.requester_id,
                    check_action=RECHECK_ACTION,
                    check_params={"request_id": request.request_id},
                )
            )
        return ActionResult(
            success=False,
            status=ResultStatus.PENDING,
            error_type=type(exc).__name__,
            error_message=f"은행의 답을 받지 못해 결과를 아직 모릅니다({exc}). 같은 요청 번호로 다시 확인합니다.",
        )

    def recheck(self, request_id: str) -> Rechecked:
        """결과 모름으로 처리 중인 요청을 같은 request_id(= Idempotency-Key)로 다시 실행해 확정을 본다(후속 확인 — followups).
        - 값이 오면 확정 성공(은행이 처음 결과를 돌려줬거나, 처음 요청이 닿지 않았던 것을 지금 한 번 실행)
        - 업무 오류(잔액 부족 등)면 확정 실패 — 은행이 그 키로 실행하지 않았다는 답
        - 또 결과를 모르거나 아직 처리 중(InProgress)이면 아직 아님(다음 확인 때 다시)
        처리 중인 요청이 아니면(이미 확정 · 없음) 확정으로 보지 않는다."""
        request = self._completed_repo.find_by_request_id(request_id)
        if request is None or request.status is not PendingStatus.PROCESSING:
            return Rechecked(is_final=False)
        spec = self._get_spec(request.action)
        try:
            with bind_request_id(request.request_id), self._requester_scope(request.requester_id):
                value = spec.execute(request.params, self._services)
        except OutcomeUnknownError:
            return Rechecked(is_final=False)
        except Exception as exc:  # noqa: BLE001 — approve 와 같은 구조화
            result = ActionResult(success=False, error_type=type(exc).__name__, error_message=str(exc))
        else:
            if isinstance(value, InProgress):
                return Rechecked(is_final=False)
            result = ActionResult(success=True, value=value)
        from .sentences import followup_line

        done = replace(request, result=result)  # 문장은 확정 결과 값으로
        return Rechecked(is_final=True, result=result, message=followup_line(done, result))

    @property
    def followup_repository(self) -> FollowupRepository | None:
        """처리 중 결과의 확인 거리 저장소(없으면 None) — FollowupService 를 만들 때 쓴다."""
        return self._followup_repo

    def resolve_in_progress(self, request_id: str, result: ActionResult) -> PendingRequest | None:
        """처리 중(PROCESSING)이던 요청이 확정되면(후속 확인 — followups.FollowupService) 끝난 요청 기록을
        EXECUTED · FAILED 와 확정 결과로 바꾼다. 이미 확정됐거나 없으면 그대로(None)."""
        request = self._completed_repo.find_by_request_id(request_id)
        if request is None or request.status is not PendingStatus.PROCESSING:
            return None
        request.status = PendingStatus.EXECUTED if result.success else PendingStatus.FAILED
        request.result = result
        request.resolved_at = datetime.now()
        self._completed_repo.save(request)
        self.note_event(request_id, "resolved", **_result_fields(result), request_status=request.status.value)
        return request

    def reject(self, request_id: str) -> PendingRequest:
        """사용자가 거절 — status=REJECTED로 바꾸고 completed_repo에도 기록(거절도 종결이라
        멱등성/후속 조회 대상). 도메인 서비스는 호출 안 함."""
        request = self._pending_repo.find_by_id(request_id)
        if request.status is not PendingStatus.PENDING:
            raise PendingRequestNotPendingError(request_id)

        request.status = PendingStatus.REJECTED
        request.resolved_at = datetime.now()
        self._pending_repo.save(request)
        self._completed_repo.save(request)
        self.note_event(request_id, "rejected")
        return request

    # ── 운영자 추적(5단계) ────────────────────────────────────────────

    @property
    def trace_repository(self) -> TraceRepository | None:
        return self._trace_repo

    def note_event(self, request_id: str, kind: str, **data) -> None:
        """추적 사건 하나를 남긴다(추적 저장소가 없으면 아무것도 안 함, 실패해도 로그만)."""
        if self._trace_repo is None:
            return
        try:
            self._trace_repo.add_event(request_id, {"kind": kind, "at": now_iso(), **plain(data)})
        except Exception:  # noqa: BLE001 — 추적 기록이 실행을 막지 않게
            logger.warning("추적 기록 실패 %s %s", request_id, kind, exc_info=True)

    def note_reply(self, request_id: str, reply: str | None, decision, seq: int | None = None) -> None:
        """사용자가 승인 카드에 답한 말과 분류(approve · reject · revise · unrelated).

        seq: 이 승인 흐름에서 몇 번째 답인지. interrupt 재개 때 LangGraph 가 tool 을 처음부터 다시 실행해 앞의 답들이
        다시 지나가므로, 같은 seq 가 이미 있으면 남기지 않는다."""
        if self._trace_repo is None:
            return
        if seq is not None:
            try:
                if any(e.get("kind") == "reply" and e.get("seq") == seq for e in self._trace_repo.events(request_id)):
                    return
            except Exception:  # noqa: BLE001
                logger.warning("추적 읽기 실패 %s", request_id, exc_info=True)
        self.note_event(
            request_id,
            "reply",
            seq=seq,
            text=reply,
            decision=getattr(decision, "action", None),
            new_params=getattr(decision, "new_params", None),
        )

    def note_message(self, thread_id: str, role: str, text: str, message_id: str | None = None) -> None:
        """대화의 말(사용자 말 · 최종 답변). 같은 message_id 는 한 번만."""
        if self._trace_repo is None or not text:
            return
        try:
            self._trace_repo.add_message(
                thread_id, {"role": role, "text": text, "at": now_iso(), "message_id": message_id}
            )
        except Exception:  # noqa: BLE001
            logger.warning("대화 기록 실패 %s", thread_id, exc_info=True)

    def get_pending(self, thread_id: str) -> list[PendingRequest]:
        """이 스레드의 PENDING 상태 요청들. 용도 세 가지:
        - 자연어 승인/취소: Agent가 "응"/"취소"를 어떤 request_id에 매핑할지 여기서 찾음
        - 재시작 복구: 프로세스가 다시 뜬 뒤 이 스레드에 진행 중이던 게 있었는지 확인
        - "지금 뭐 승인 대기 중이야?" 같은 직접 질문
        복구 시에도 여기서 나온 걸 그냥 실행하는 게 아니라 사용자에게 다시 보여주고
        새 approve() 호출을 받아야 함 — PENDING 상태만으로 자동 실행 금지."""
        return [
            request
            for request in self._pending_repo.find_by_thread_id(thread_id)
            if request.status is PendingStatus.PENDING
        ]

    def get_history(self, thread_id: str) -> list[PendingRequest]:
        """후속 결과 조회("아까 이체가 됐어?"). completed_repo.find_by_thread_id 그대로
        위임 — 각 PendingRequest.status/result로 성공/실패/거절 여부와 처리 내용을 알 수 있음."""
        return self._completed_repo.find_by_thread_id(thread_id)

    def find_request(self, request_id: str) -> PendingRequest | None:
        """request_id 로 끝난 요청(우선) 또는 대기 요청을 찾는다. 없으면 None.
        tool 이 interrupt 재개로 다시 실행될 때 처음 제안 내용을 다시 쓰려고 쓴다
        (confirm_conditional_transfer 가 이체액을 다시 계산하지 않도록)."""
        completed = self._completed_repo.find_by_request_id(request_id)
        if completed is not None:
            return completed
        return self._find_pending_if_exists(request_id)

    @staticmethod
    def _ensure_same_proposal(request: PendingRequest, proposed_hash: str) -> None:
        expected = request.proposed_params_hash or request.params_hash
        if expected is not None and expected != proposed_hash:
            raise IdempotencyConflictError(request.request_id)

    def _get_spec(self, action: str) -> ActionSpec:
        spec = self._actions.get(action)
        if spec is None:
            raise ActionNotRegisteredError(action)
        return spec

    @staticmethod
    def _check_required_params(action: str, spec: ActionSpec, params: dict) -> None:
        missing = [name for name in spec.required_params if name not in params]
        if missing:
            raise MissingParamsError(action, missing)

    def _own_account_check(self, requester_id: str):
        """출처 검사용: 이 계좌가 요청자 본인 것인가(계좌 조회 액션의 소유권 검사를 그대로 — 은행 백엔드는 은행에 묻는다)."""
        spec = self._actions.get("account.get_account")
        if spec is None:
            return None

        def is_own(account_id: str) -> bool:
            try:
                with self._requester_scope(requester_id):
                    spec.verify_owner({"account_id": account_id}, requester_id)
            except Exception:  # noqa: BLE001 — 남의 계좌 · 없는 계좌 · 조회 실패는 모두 "본인 계좌 아님"
                return False
            return True

        return is_own

    def _find_pending_if_exists(self, request_id: str) -> PendingRequest | None:
        try:
            return self._pending_repo.find_by_id(request_id)
        except PendingRequestNotFoundError:
            return None


def _claimed(sourced) -> set:
    """출처 검사 대상 값들(수정 전) — revise 는 바뀐 값만 다시 본다."""
    return {c.alternatives for c in sourced.amounts} | {c.value for c in sourced.accounts} | {b[1] for b in sourced.banks}


def _result_fields(result: ActionResult) -> dict:
    return {
        "status": result.status.value if result.status else None,
        "success": result.success,
        "error_type": result.error_type,
        "error_message": result.error_message,
        "value": result.value,
    }
