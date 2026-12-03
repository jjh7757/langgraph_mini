"""후속 메시지(설계서 D2): "처리 중"으로 끝난 실행을 thread 별로 기억했다가, 확정되면 그 대화에 한 번만 알린다.

흐름
  1) OrchestrationService.approve() 가 도메인 서비스의 InProgress 를 받으면 FollowupRepository.save(Followup)
     (요청은 PROCESSING, LLM 에게는 "처리 중 — 완료 아님").
  2) CLI 는 입력을 받기 전마다, 웹은 프런트가 몇 초마다 FollowupService.check(thread_id) 를 부른다.
     → 아직 안 알린 것마다 orchestration.query(check_action, check_params, requester_id) 로 다시 확인
     → 확정(value.is_final)이면 mark_delivered 로 "처음 알리는 쪽"만 메시지를 받는다(두 번 확인해도 한 번)
     → orchestration.resolve_in_progress 로 끝난 요청 기록을 EXECUTED · FAILED 로 바꾼다.
  3) 받은 메시지는 호출한 쪽(agent/graph.deliver_followups)이 그래프 상태(메시지 기록)에도 붙인다.

확인할 값(value)은 is_final(bool) · final_message() · to_action_result() 를 가진 도메인 객체
(interbank.domain.InterbankTransfer, 그리고 6단계의 domain.Rechecked — 결과 모름(OutcomeUnknownError)으로 처리 중이 된
모든 실행형 요청을 orchestration.recheck 가 같은 키로 다시 실행해 본 결과).

저장소: Memory(시험) · JSON(CLI — 승인 대기 저장소처럼 data/…/followups.json) · Redis(웹 — 승인 대기와 같은 Redis).
"""

import json
import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Protocol

from .. import json_codec as codec
from ..json_file_store import JsonFileStore
from .domain import RECHECK_ACTION

logger = logging.getLogger(__name__)

FOLLOWUP_PREFIX = "[후속 안내]"


@dataclass
class Followup:
    request_id: str
    thread_id: str
    requester_id: str
    check_action: str
    check_params: dict
    created_at: datetime = field(default_factory=datetime.now)
    delivered_at: datetime | None = None
    message: str | None = None


class FollowupRepository(Protocol):
    def save(self, followup: Followup) -> None: ...
    def find_waiting(self, thread_id: str) -> list[Followup]: ...
    def mark_delivered(self, request_id: str, message: str) -> bool:
        """처음 표시한 쪽만 True(이미 알렸으면 False) — 같은 후속 메시지는 한 번만."""
        ...


class MemoryFollowupRepository:
    def __init__(self) -> None:
        self._items: dict[str, Followup] = {}
        self._lock = threading.Lock()

    def save(self, followup: Followup) -> None:
        with self._lock:
            self._items.setdefault(followup.request_id, followup)

    def find_waiting(self, thread_id: str) -> list[Followup]:
        with self._lock:
            return [f for f in self._items.values() if f.thread_id == thread_id and f.delivered_at is None]

    def mark_delivered(self, request_id: str, message: str) -> bool:
        with self._lock:
            item = self._items.get(request_id)
            if item is None or item.delivered_at is not None:
                return False
            item.delivered_at, item.message = datetime.now(), message
            return True


class JsonFollowupRepository:
    """파일 하나(JsonFileStore). 작업마다 파일을 다시 읽어 다른 프로세스가 쓴 것도 본다(잠금은 프로세스 안에서만)."""

    def __init__(self, path: str | Path = "data/followups.json") -> None:
        self._store = JsonFileStore(path)
        self._lock = threading.Lock()

    def save(self, followup: Followup) -> None:
        with self._lock:
            items = self._store.load()
            items.setdefault(followup.request_id, followup)
            self._store.save_all(items)

    def find_waiting(self, thread_id: str) -> list[Followup]:
        with self._lock:
            return [f for f in self._store.load().values() if f.thread_id == thread_id and f.delivered_at is None]

    def mark_delivered(self, request_id: str, message: str) -> bool:
        with self._lock:
            items = self._store.load()
            item = items.get(request_id)
            if item is None or item.delivered_at is not None:
                return False
            item.delivered_at, item.message = datetime.now(), message
            self._store.save_all(items)
            return True


class RedisFollowupRepository:
    """followup:{request_id} = JSON, followup:thread:{thread_id} = 아직 안 알린 request_id 집합.
    "한 번만"은 SET followup:delivered:{request_id} NX 로 정한다(여러 웹 프로세스 · 동시 조회에도 하나만 이김)."""

    TTL_SECONDS = 7 * 24 * 60 * 60

    def __init__(self, client) -> None:
        self._client = client

    def save(self, followup: Followup) -> None:
        key = f"followup:{followup.request_id}"
        self._client.set(key, json.dumps(codec.encode(followup)), ex=self.TTL_SECONDS, nx=True)
        thread_key = f"followup:thread:{followup.thread_id}"
        self._client.sadd(thread_key, followup.request_id)
        self._client.expire(thread_key, self.TTL_SECONDS)

    def find_waiting(self, thread_id: str) -> list[Followup]:
        items = []
        for request_id in self._client.smembers(f"followup:thread:{thread_id}"):
            raw = self._client.get(f"followup:{request_id}")
            if raw is not None:
                items.append(codec.decode(json.loads(raw)))
        return [f for f in items if f.delivered_at is None]

    def mark_delivered(self, request_id: str, message: str) -> bool:
        if not self._client.set(f"followup:delivered:{request_id}", "1", ex=self.TTL_SECONDS, nx=True):
            return False
        raw = self._client.get(f"followup:{request_id}")
        if raw is not None:
            item = codec.decode(json.loads(raw))
            item.delivered_at, item.message = datetime.now(), message
            self._client.set(f"followup:{request_id}", json.dumps(codec.encode(item)), ex=self.TTL_SECONDS)
            self._client.srem(f"followup:thread:{item.thread_id}", request_id)
        return True


class FollowupService:
    def __init__(self, orchestration, repo: FollowupRepository) -> None:
        self._orchestration = orchestration
        self._repo = repo

    def check(self, thread_id: str) -> list[str]:
        """이 대화에서 처리 중이던 것 중 확정된 것의 후속 메시지(처음 알리는 것만). 아직이면 빈 목록."""
        messages: list[str] = []
        for item in sorted(self._repo.find_waiting(thread_id), key=lambda f: f.created_at):
            try:
                if item.check_action == RECHECK_ACTION:  # 6단계: 결과 모름 → 같은 키로 다시 실행해 확정(모든 실행형 액션)
                    value = self._orchestration.recheck(item.request_id)
                else:
                    value = self._orchestration.query(item.check_action, item.check_params, item.requester_id)
            except Exception:  # noqa: BLE001 — 확인 실패(은행 연결 등)는 다음 확인 때 다시 본다
                logger.warning("후속 확인 실패 %s", item.request_id, exc_info=True)
                continue
            if not getattr(value, "is_final", False):
                continue
            message = f"{FOLLOWUP_PREFIX} {value.final_message()}"
            if self._repo.mark_delivered(item.request_id, message):
                self._orchestration.resolve_in_progress(item.request_id, value.to_action_result())
                note = getattr(self._orchestration, "note_event", None)
                if note is not None:  # 운영자 추적(5단계)
                    note(item.request_id, "followup", thread_id=thread_id, text=message)
                messages.append(message)
        return messages
