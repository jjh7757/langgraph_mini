"""은행 A → 허브 호출(SPEC 3절): 이 은행 개인키로 서명해 부르고, 허브 응답 서명을 허브 공개키로 검증한다(2.5).

허브 호출은 이 모듈과 interbank 서비스 안에서만 한다 — LLM 에이전트의 도구로 주지 않는다(SPEC 6절).
설정은 호출 때마다 get_settings() 에서 읽고, 시험은 `hub.override(...)` 로 바꿔 끼운다(가짜 허브 transport 등).
"""

import logging
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from bank_server.core.config import get_settings
from bank_server.domains.interbank import signing

logger = logging.getLogger(__name__)


@dataclass
class HubReply:
    """허브 응답. status 가 None 이면 응답을 못 받음(연결 오류 · 타임아웃).
    verified 가 False 면 응답 서명이 없거나 틀림 → 본문을 믿지 않는다(SPEC 2.5)."""

    status: int | None
    body: dict[str, Any] = field(default_factory=dict)
    verified: bool = True
    error: str | None = None  # 응답을 못 받은 이유(로그 · 메시지용)
    # 이 호출의 원문(5단계 운영자 추적 — SPEC 2.5 권장 보관): 서명된 요청 헤더 · 본문, 응답 상태 · 헤더 · 본문.
    # X-Api-Key 는 가린다. 다른 은행 이체 호출만 service 가 DB 에 남긴다.
    exchange: dict[str, Any] | None = None

    @property
    def trusted(self) -> bool:
        """응답을 받았고 서명도 맞는 2xx · 4xx."""
        return self.status is not None and self.status < 500 and self.verified


@dataclass
class HubConfig:
    url: str
    api_key: str
    signing_key: str
    hub_public_key: str
    bank_code: str
    timeout: float


class HubNotConfigured(Exception):
    pass


class HubClient:
    def __init__(self) -> None:
        self._override: dict[str, Any] = {}
        self._transport: httpx.AsyncBaseTransport | None = None

    def override(self, *, transport: httpx.AsyncBaseTransport | None = None, **values: Any) -> None:
        """시험용: 설정 값(url · api_key · signing_key · hub_public_key · bank_code · timeout)과 transport 를 바꾼다."""
        self._override = values
        self._transport = transport

    def reset(self) -> None:
        self._override = {}
        self._transport = None

    def config(self) -> HubConfig:
        s = get_settings()
        values = {
            "url": s.hub_url,
            "api_key": s.hub_api_key.get_secret_value() if s.hub_api_key else None,
            "signing_key": s.signing_key.get_secret_value() if s.signing_key else None,
            "hub_public_key": s.hub_public_key,
            "bank_code": s.bank_code,
            "timeout": s.hub_timeout_seconds,
            **self._override,
        }
        if not (values["url"] and values["api_key"] and values["signing_key"] and values["hub_public_key"]):
            raise HubNotConfigured()
        values["url"] = values["url"].rstrip("/")
        return HubConfig(**values)

    def configured(self) -> bool:
        try:
            self.config()
        except HubNotConfigured:
            return False
        return True

    async def call(self, method: str, path: str, payload: dict | None = None) -> HubReply:
        """path 는 `/v1/...`(서명 PATH 와 같음, SPEC 2.2). 재전송할 때도 서명은 새로 만든다."""
        cfg = self.config()
        body = signing.dumps(payload) if payload is not None else b""
        signed = signing.sign_request(cfg.signing_key, method, path, body)
        headers = {
            "X-Bank-Code": cfg.bank_code,
            "X-Api-Key": cfg.api_key,
            "Content-Type": "application/json",
            **signed,
        }
        exchange: dict[str, Any] = {
            "method": method,
            "path": path,
            "request_headers": {**headers, "X-Api-Key": mask_secret(cfg.api_key)},
            "request_body": body.decode("utf-8", errors="replace"),
        }
        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(base_url=cfg.url, timeout=cfg.timeout, transport=self._transport) as client:
                res = await client.request(method, path, content=body, headers=headers)
        except httpx.HTTPError as exc:  # 연결 오류 · 타임아웃: 결과를 모른다
            logger.warning("허브 호출 실패 %s %s: %s", method, path, type(exc).__name__)
            exchange.update(error=type(exc).__name__, elapsed_ms=round((time.perf_counter() - started) * 1000))
            return HubReply(None, {}, error=type(exc).__name__, exchange=exchange)
        exchange.update(
            response_status=res.status_code,
            response_headers={k: v for k, v in res.headers.items() if k.lower() in _KEPT_RESPONSE_HEADERS},
            response_body=res.content.decode("utf-8", errors="replace"),
            elapsed_ms=round((time.perf_counter() - started) * 1000),
        )
        try:
            data = res.json()
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        verified = True
        if res.status_code < 500:  # 5xx 는 서명이 없어도 된다(SPEC 2.5) — 어차피 결과를 모르는 것으로 본다
            verified = signing.verify_response(
                cfg.hub_public_key,
                res.headers.get("x-response-timestamp"),
                res.status_code,
                signed["X-Signature"],
                res.content,
                res.headers.get("x-response-signature"),
            )
            if not verified:
                logger.warning("허브 응답 서명 검증 실패 %s %s (본문을 믿지 않음)", method, path)
        exchange["verified"] = verified
        return HubReply(res.status_code, data, verified, exchange=exchange)


hub = HubClient()

_KEPT_RESPONSE_HEADERS = {"content-type", "x-response-timestamp", "x-response-signature", "x-signature-alg", "date"}


def mask_secret(value: str | None) -> str:
    """비밀 값 가리기 — 앞 4자만 남긴다(어느 키였는지 맞춰 볼 수 있게, 값은 알 수 없게)."""
    if not value:
        return ""
    return value[:4] + "…(가림)"


def transfer_outcome(reply: HubReply) -> tuple[str | None, str | None, str | None, str | None]:
    """3.3 · 3.4 응답 → (확정 상태, holder_name, fail_code, fail_message). 확정 상태가 None 이면 아직 모름.

    SPEC 3.3: 되돌릴지는 본문의 status 로만 정한다. FAILED 만 되돌리고 202 · status 없는 4xx · 5xx ·
    타임아웃 · 서명 검증 실패는 되돌리지 않는다(돈이 이미 나갔을 수 있다)."""
    if not reply.trusted:
        return None, None, None, None
    status = reply.body.get("status")
    if status == "COMPLETED" and reply.status == 200:
        return "COMPLETED", reply.body.get("holder_name"), None, None
    if status == "FAILED":
        code = reply.body.get("error") or reply.body.get("fail_code") or "FAILED"
        message = reply.body.get("message") or reply.body.get("fail_message") or ""
        return "FAILED", None, code, message
    return None, None, None, None
