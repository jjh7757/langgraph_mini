"""운영자 추적 기록(5단계, 설계서 D5) — 에이전트 쪽 몫.

추적 ID = D1 의 키(request_id = tool_call_id = 은행 Idempotency-Key → 허브 transfer_id). 에이전트는 그 키로
"무슨 말에서 시작해 어떤 승인 카드가 떴고, 사용자가 뭐라고 답했고, 결과가 무엇이었나"를 남긴다. 은행 · 허브 쪽은
그쪽 관리자 API 로 같은 키를 따라간다(api/ops.py 가 한 화면으로 모음).

남기는 것
  - 요청별 사건(request_id → 시간순 목록): proposed(action · params · 승인 내용 해시 · thread) · revised · reply(사용자가
    승인 카드에 답한 말 · 분류) · approved(실행 직전 해시 확인) · result(성공 · 실패 · 처리 중, 값) · rejected ·
    resolved(처리 중 → 확정) · followup(후속 메시지).
  - 대화별 말(thread_id → 사용자 말 · 최종 답변) — 그래프가 차례마다 남긴다(agent/graph.py).
  - 최근 요청 목록(운영자 화면 첫 페이지).

저장소: Memory(시험) · JSON(CLI — 승인 대기 저장소 옆 data/trace.json) · Redis(웹 — 승인 대기와 같은 Redis, 7일).
기록은 운영 보조라 실패해도 대화 · 실행을 막지 않는다(OrchestrationService 가 예외를 삼키고 로그만).
"""

import json
import threading
from dataclasses import fields, is_dataclass
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

MAX_MESSAGES_PER_THREAD = 200
MAX_RECENT = 500


def plain(value: Any) -> Any:
    """dataclass · Enum · 날짜를 JSON 으로 쓸 수 있는 값으로(보여 주기 전용)."""
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: plain(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [plain(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


class TraceRepository(Protocol):
    def add_event(self, request_id: str, event: dict) -> None: ...
    def events(self, request_id: str) -> list[dict]: ...
    def add_message(self, thread_id: str, message: dict) -> None:
        """같은 message_id 는 한 번만."""
        ...
    def messages(self, thread_id: str) -> list[dict]: ...
    def recent(self, limit: int = 50) -> list[dict]:
        """최근 요청 요약(새것 먼저): request_id · thread_id · action · at."""
        ...


class MemoryTraceRepository:
    def __init__(self) -> None:
        self._events: dict[str, list[dict]] = {}
        self._messages: dict[str, list[dict]] = {}
        self._recent: list[dict] = []
        self._lock = threading.Lock()

    def add_event(self, request_id: str, event: dict) -> None:
        with self._lock:
            first = request_id not in self._events
            self._events.setdefault(request_id, []).append(event)
            if first:
                self._recent.insert(0, _summary(request_id, event))
                del self._recent[MAX_RECENT:]

    def events(self, request_id: str) -> list[dict]:
        with self._lock:
            return list(self._events.get(request_id, []))

    def add_message(self, thread_id: str, message: dict) -> None:
        with self._lock:
            items = self._messages.setdefault(thread_id, [])
            if message.get("message_id") and any(m.get("message_id") == message["message_id"] for m in items):
                return
            items.append(message)
            del items[:-MAX_MESSAGES_PER_THREAD]

    def messages(self, thread_id: str) -> list[dict]:
        with self._lock:
            return list(self._messages.get(thread_id, []))

    def recent(self, limit: int = 50) -> list[dict]:
        with self._lock:
            return list(self._recent[:limit])


class JsonTraceRepository:
    """파일 하나. 작업마다 다시 읽어 다른 프로세스(재시작 전 · 후)가 쓴 것도 본다."""

    def __init__(self, path: str | Path = "data/trace.json") -> None:
        self._path = Path(path)
        self._lock = threading.Lock()

    def _load(self) -> dict:
        if not self._path.exists():
            return {"events": {}, "messages": {}, "recent": []}
        return json.loads(self._path.read_text(encoding="utf-8"))

    def _save(self, data: dict) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._path)

    def add_event(self, request_id: str, event: dict) -> None:
        with self._lock:
            data = self._load()
            first = request_id not in data["events"]
            data["events"].setdefault(request_id, []).append(event)
            if first:
                data["recent"].insert(0, _summary(request_id, event))
                del data["recent"][MAX_RECENT:]
            self._save(data)

    def events(self, request_id: str) -> list[dict]:
        with self._lock:
            return list(self._load()["events"].get(request_id, []))

    def add_message(self, thread_id: str, message: dict) -> None:
        with self._lock:
            data = self._load()
            items = data["messages"].setdefault(thread_id, [])
            if message.get("message_id") and any(m.get("message_id") == message["message_id"] for m in items):
                return
            items.append(message)
            del items[:-MAX_MESSAGES_PER_THREAD]
            self._save(data)

    def messages(self, thread_id: str) -> list[dict]:
        with self._lock:
            return list(self._load()["messages"].get(thread_id, []))

    def recent(self, limit: int = 50) -> list[dict]:
        with self._lock:
            return list(self._load()["recent"][:limit])


class RedisTraceRepository:
    """trace:req:{request_id} = 사건 목록(LIST), trace:thread:{thread_id} = 말 목록(LIST),
    trace:msgids:{thread_id} = 남긴 message_id(SET), trace:recent = 최근 요청 요약(LIST, 앞이 새것)."""

    TTL_SECONDS = 7 * 24 * 60 * 60

    def __init__(self, client) -> None:
        self._client = client

    def add_event(self, request_id: str, event: dict) -> None:
        key = f"trace:req:{request_id}"
        length = self._client.rpush(key, json.dumps(event, ensure_ascii=False))
        self._client.expire(key, self.TTL_SECONDS)
        if length == 1:
            self._client.lpush("trace:recent", json.dumps(_summary(request_id, event), ensure_ascii=False))
            self._client.ltrim("trace:recent", 0, MAX_RECENT - 1)

    def events(self, request_id: str) -> list[dict]:
        return [json.loads(raw) for raw in self._client.lrange(f"trace:req:{request_id}", 0, -1)]

    def add_message(self, thread_id: str, message: dict) -> None:
        if message.get("message_id"):
            ids = f"trace:msgids:{thread_id}"
            if not self._client.sadd(ids, message["message_id"]):
                return
            self._client.expire(ids, self.TTL_SECONDS)
        key = f"trace:thread:{thread_id}"
        self._client.rpush(key, json.dumps(message, ensure_ascii=False))
        self._client.ltrim(key, -MAX_MESSAGES_PER_THREAD, -1)
        self._client.expire(key, self.TTL_SECONDS)

    def messages(self, thread_id: str) -> list[dict]:
        return [json.loads(raw) for raw in self._client.lrange(f"trace:thread:{thread_id}", 0, -1)]

    def recent(self, limit: int = 50) -> list[dict]:
        return [json.loads(raw) for raw in self._client.lrange("trace:recent", 0, limit - 1)]


def _summary(request_id: str, event: dict) -> dict:
    return {
        "request_id": request_id,
        "thread_id": event.get("thread_id"),
        "action": event.get("action"),
        "at": event.get("at"),
    }
