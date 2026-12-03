"""운영자 추적 화면(5단계, 설계서 D5 — 사용 장면 6).

한 요청을 한 화면에서 따라간다. 추적 ID = D1 의 키(request_id = tool_call_id = 은행 Idempotency-Key → 허브 transfer_id):

    대화의 그 말 → 승인 카드(params · 승인 내용 해시 · 제안 · 승인 시각 · 답한 말) → Orchestration 결과(성공 · 실패 ·
    처리 중, 후속 메시지) → 은행 A(멱등 키 기록 · 거래 행 · 다른 은행 이체 행과 상태 변화 · 중간 계정) → 허브(transfer_id,
    허브가 보낸 상태, 서명된 요청 · 응답 원문)

경로(모두 운영자 토큰 — 헤더 X-Ops-Token, 설정 LANGGRAPH_MINI_OPS_TOKEN):
    GET /ops/trace                       화면(정적 HTML — 데이터는 아래 API 를 토큰으로 부름)
    GET /ops/api/requests?limit=50        최근 요청 목록
    GET /ops/api/trace/{request_id}       한 요청의 전체 추적
토큰 헤더가 없으면 401, 틀리거나 서버에 토큰이 설정되지 않았으면 403.

은행 A 는 관리자 API(GET /v1/admin/trace/{key}, X-Admin-Token = 설정 OPS_BANK_ADMIN_TOKEN — 사용자 JWT 와 따로)로,
허브는 설정(OPS_HUB_URL · OPS_HUB_ADMIN_TOKEN)이 있으면 허브 devserver 의 기존 관리자 API(/admin/transfers/{id}/events ·
/evidence)로 보고, 없으면 은행 A 가 보관한 허브 호출 원문을 보여 준다. 원문 · 해시는 그대로, 비밀(키 · 토큰 · 비밀번호 ·
JWT)은 가린다(mask_secrets).
"""

import contextlib
import os
import re
import secrets
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import FileResponse

from ..orchestration.trace import plain

OPS_TOKEN_ENV = "LANGGRAPH_MINI_OPS_TOKEN"
BANK_ADMIN_TOKEN_ENV = "OPS_BANK_ADMIN_TOKEN"
HUB_URL_ENV = "OPS_HUB_URL"
HUB_ADMIN_TOKEN_ENV = "OPS_HUB_ADMIN_TOKEN"
STATIC_DIR = Path(__file__).resolve().parent / "static"

# 이름으로 가리는 칸(대소문자 무시). idempotency_key · request_hash · params_hash · X-Signature 는 비밀이 아니다(그대로).
_SECRET_NAMES = re.compile(
    r"^(x-api-key|api[_-]?key|x-admin-token|admin[_-]?token|authorization|access[_-]?token|token|password|"
    r"secret|.*_secret|signing[_-]?key|private[_-]?key|jwt[_-]?secret[_-]?key|x-ops-token)$",
    re.IGNORECASE,
)
_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
MASK = "…(가림)"


def mask_value(value: Any) -> Any:
    if isinstance(value, str):
        if not value or value.endswith(MASK):
            return value
        return value[:4] + MASK
    return MASK if value is not None else None


def mask_secrets(value: Any) -> Any:
    """이름이 비밀인 칸은 앞 4자만 남기고, 글 속 JWT(eyJ….….…)는 통째로 가린다."""
    if isinstance(value, dict):
        return {k: (mask_value(v) if _SECRET_NAMES.match(str(k)) else mask_secrets(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [mask_secrets(v) for v in value]
    if isinstance(value, str):
        return _JWT.sub("eyJ" + MASK, value)
    return value


class TraceAssembler:
    """에이전트 추적 기록 + 은행 A 관리자 API + (있으면) 허브 관리자 API 를 한 요청 단위로 모은다."""

    def __init__(
        self,
        orchestration,
        *,
        bank_base_url: str | None,
        bank_admin_token: str | None,
        hub_url: str | None = None,
        hub_admin_token: str | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 10.0,
        db_scope: Callable[[], AbstractContextManager] | None = None,
    ) -> None:
        """db_scope: 에이전트 저장소(끝난 요청 — 웹은 Postgres)를 읽을 때 걸 범위(웹은 request_transaction)."""
        self.orchestration = orchestration
        self.db_scope = db_scope or contextlib.nullcontext
        self.bank_base_url = bank_base_url.rstrip("/") if bank_base_url else None
        self.bank_admin_token = bank_admin_token
        self.hub_url = hub_url.rstrip("/") if hub_url else None
        self.hub_admin_token = hub_admin_token
        self.transport = transport
        self.timeout = timeout

    @classmethod
    def from_env(cls, orchestration, bank_base_url: str | None, db_scope=None) -> "TraceAssembler":
        return cls(
            orchestration,
            bank_base_url=bank_base_url,
            bank_admin_token=os.environ.get(BANK_ADMIN_TOKEN_ENV) or None,
            hub_url=os.environ.get(HUB_URL_ENV) or None,
            hub_admin_token=os.environ.get(HUB_ADMIN_TOKEN_ENV) or None,
            db_scope=db_scope,
        )

    @property
    def _trace_repo(self):
        return getattr(self.orchestration, "trace_repository", None)

    # ── 목록 ──────────────────────────────────────────────────────────
    def recent(self, limit: int = 50) -> list[dict]:
        repo = self._trace_repo
        if repo is None:
            return []
        out = []
        with self.db_scope():
            requests = {item["request_id"]: self.orchestration.find_request(item["request_id"])
                        for item in repo.recent(limit)}
        for item in repo.recent(limit):
            request = requests.get(item["request_id"])
            out.append({
                **item,
                "status": request.status.value if request is not None else None,
                "result": (request.result.status.value if request is not None and request.result else None),
            })
        return out

    # ── 한 요청 ──────────────────────────────────────────────────────
    def trace(self, request_id: str) -> dict:
        repo = self._trace_repo
        events = repo.events(request_id) if repo is not None else []
        with self.db_scope():
            request = self.orchestration.find_request(request_id)
        bank = self._bank_trace(request_id)
        if not events and request is None and not (bank.get("data")):
            raise KeyError(request_id)  # 에이전트에도 은행 A 에도 이 키의 기록이 없음
        thread_id = request.thread_id if request is not None else next(
            (e.get("thread_id") for e in events if e.get("thread_id")), None
        )
        messages = repo.messages(thread_id) if repo is not None and thread_id else []
        proposed = next((e for e in events if e["kind"] == "proposed"), None)
        # 6단계: 출처 검사에 막혀 승인 카드가 안 뜬 요청은 "unsourced" 사건만 있다 — 그 사건으로 말 · action 을 잇는다
        unsourced = [e for e in events if e["kind"] == "unsourced"]
        first = proposed or (unsourced[0] if unsourced else None)
        said = None
        if first is not None:
            before = [m for m in messages if m["role"] == "user" and m["at"] <= first["at"]]
            said = before[-1] if before else None
        turn = _request_turn(messages, said, events)

        transfer_ids = [t["transfer_id"] for t in (bank.get("data") or {}).get("interbank_transfers", [])]
        hub = self._hub_trace(transfer_ids, bank.get("data"))

        result = {
            "request_id": request_id,
            "trace_keys": {
                "request_id": request_id,
                "tool_call_id": request_id,
                "bank_idempotency_key": request_id,
                "hub_transfer_ids": transfer_ids,
            },
            # 에이전트 기록이 없으면(은행 API 를 직접 부른 요청 — compose 확인 스크립트 등) 은행 · 허브 칸만 채운다
            "agent_record": bool(events or request is not None),
            # 6단계(다-5): 그 요청의 차례(사용자 말 → 최종 답 — 재시작 복구 뒤의 답까지)를 먼저, 나머지는 접어서(others)
            "conversation": {"thread_id": thread_id, "said": said, "turn": turn,
                             "others": [m for m in messages if m not in turn], "messages": messages},
            "approval": {
                "action": request.action if request is not None else (first or {}).get("action"),
                "proposed": proposed,
                "unsourced": unsourced,  # 6단계: 출처 없는 값으로 막힌 제안(승인 카드 없음) · 막힌 수정
                "revisions": [e for e in events if e["kind"] == "revised"],
                "replies": [e for e in events if e["kind"] == "reply"],
                "approved": next((e for e in events if e["kind"] == "approved"), None),
                "rejected": next((e for e in events if e["kind"] == "rejected"), None),
                "params": plain(request.params) if request is not None else (proposed or {}).get("params"),
                "params_hash": request.params_hash if request is not None else (proposed or {}).get("params_hash"),
            },
            "orchestration": {
                "status": request.status.value if request is not None else None,
                "created_at": plain(request.created_at) if request is not None else None,
                "resolved_at": plain(request.resolved_at) if request is not None else None,
                "result": plain(request.result) if request is not None and request.result is not None else None,
                "first_result": next((e for e in events if e["kind"] == "result"), None),
                "resolved": next((e for e in events if e["kind"] == "resolved"), None),
                "followups": [e for e in events if e["kind"] == "followup"],
            },
            "events": events,
            "bank": bank,
            "hub": hub,
        }
        return mask_secrets(result)

    def _get(self, url: str, headers: dict[str, str]) -> tuple[int | None, Any, str | None]:
        try:
            with httpx.Client(timeout=self.timeout, transport=self.transport) as http:
                reply = http.get(url, headers=headers)
        except httpx.HTTPError as exc:
            return None, None, type(exc).__name__
        try:
            data = reply.json()
        except ValueError:
            data = reply.text
        return reply.status_code, data, None

    def _bank_trace(self, key: str) -> dict:
        if not self.bank_base_url:
            return {"available": False, "reason": "은행 백엔드가 아님(LANGGRAPH_MINI_BACKEND=bank 일 때만)"}
        if not self.bank_admin_token:
            return {"available": False, "reason": f"{BANK_ADMIN_TOKEN_ENV} 가 설정되지 않음"}
        status, data, error = self._get(f"{self.bank_base_url}/v1/admin/trace/{key}",
                                        {"X-Admin-Token": self.bank_admin_token})
        if status == 200:
            return {"available": True, "data": data}
        if status == 404:
            return {"available": True, "data": None, "reason": "은행 A 에 이 키의 기록이 없음(은행을 부르지 않은 요청 · 거절 등)"}
        return {"available": False, "reason": error or f"은행 관리자 API {status}", "detail": data}

    def _hub_trace(self, transfer_ids: list[str], bank_data: dict | None) -> dict:
        if not transfer_ids:
            return {"source": None, "transfers": [], "reason": "허브를 거친 이체가 아님"}
        if self.hub_url and self.hub_admin_token:
            transfers = []
            for tid in transfer_ids:
                headers = {"X-Admin-Token": self.hub_admin_token}
                s1, events, e1 = self._get(f"{self.hub_url}/admin/transfers/{tid}/events", headers)
                s2, evidence, e2 = self._get(f"{self.hub_url}/admin/transfers/{tid}/evidence", headers)
                transfers.append({
                    "transfer_id": tid,
                    "events": events if s1 == 200 else None,
                    "evidence": evidence if s2 == 200 else None,
                    "errors": [x for x in (e1, e2) if x] + [f"HTTP {s}" for s in (s1, s2) if s not in (200, None)],
                })
            if all(t["events"] is not None for t in transfers):
                return {"source": "hub_admin_api", "transfers": transfers}
        # 허브 관리자 API 를 못 쓰면 은행 A 가 보관한 허브 호출 원문(서명된 요청 · 응답)으로
        kept = [
            {"transfer_id": t["transfer_id"], "hub_exchanges": t.get("hub_exchanges", [])}
            for t in (bank_data or {}).get("interbank_transfers", [])
        ]
        return {"source": "bank_kept_raw", "transfers": kept}


def _request_turn(messages: list[dict], said: dict | None, events: list[dict]) -> list[dict]:
    """그 요청의 차례: 요청을 낳은 사용자 말부터, 요청이 끝난(결과 · 거절) 뒤 처음 나온 최종 답까지. 그 사이의 사용자 말
    (재시작 뒤 "응 아까 그거 보내" 등)도 넣는다. 끝나지 않았으면 제안 뒤 처음 나온 답까지."""
    if said is None or said not in messages:
        return []
    ends = [e["at"] for e in events if e["kind"] in ("result", "rejected")] or [
        e["at"] for e in events if e["kind"] in ("proposed", "unsourced")]
    end_at = ends[0] if ends else said["at"]
    turn = []
    for message in messages[messages.index(said):]:
        turn.append(message)
        if message["role"] == "assistant" and message["at"] >= end_at:
            break
    return turn


def build_ops_router(get_assembler: Callable[[], TraceAssembler | None], ops_token: Callable[[], str | None]) -> APIRouter:
    """get_assembler · ops_token 은 요청마다 부른다(앱 lifespan 뒤에 정해지는 값 · 시험에서 바꿔 끼움)."""

    def require_ops(x_ops_token: Annotated[str | None, Header()] = None) -> None:
        if not x_ops_token:
            raise HTTPException(status_code=401, detail="운영자 토큰(X-Ops-Token)이 필요합니다.")
        configured = ops_token()
        if not configured or not secrets.compare_digest(x_ops_token.encode(), configured.encode()):
            raise HTTPException(status_code=403, detail="운영자 토큰이 맞지 않습니다.")

    router = APIRouter(prefix="/ops")

    @router.get("/trace")
    def ops_page() -> FileResponse:
        # 화면 껍데기(데이터 없음) — 운영자 토큰이 설정된 서버에서만 연다. 데이터는 /ops/api/* 를 토큰으로 부른다
        # (브라우저 주소 이동에는 헤더를 못 붙이므로 화면에서 토큰을 받아 sessionStorage 에 두고 API 에 붙인다).
        if not ops_token():
            raise HTTPException(status_code=403, detail="운영자 화면이 꺼져 있습니다(운영자 토큰 설정 없음).")
        return FileResponse(STATIC_DIR / "ops.html")

    @router.get("/api/requests", dependencies=[Depends(require_ops)])
    def ops_requests(limit: int = 50) -> dict:
        assembler = get_assembler()
        if assembler is None:
            raise HTTPException(status_code=503, detail="추적을 쓸 수 없습니다(Orchestration 없음).")
        return {"requests": mask_secrets(assembler.recent(min(max(limit, 1), 500)))}

    @router.get("/api/trace/{request_id}", dependencies=[Depends(require_ops)])
    def ops_trace(request_id: str) -> dict:
        assembler = get_assembler()
        if assembler is None:
            raise HTTPException(status_code=503, detail="추적을 쓸 수 없습니다(Orchestration 없음).")
        try:
            return assembler.trace(request_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="이 요청의 기록이 없습니다.") from None

    return router
