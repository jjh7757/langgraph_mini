"""Ed25519 요청 · 응답 서명(ClearingHub SPEC 2.2 · 2.3 · 2.5). SPEC "빠른 시작" 2단계 signing.py 와 같은 계산.

    요청: message = X-Timestamp \\n METHOD \\n PATH \\n body
          PATH 는 은행 → 허브면 /v1 부터, 허브 → 은행이면 base_url 뒤 부분(/receive 등)
    응답: message = X-Response-Timestamp \\n STATUS \\n 요청의 X-Signature \\n body

본문은 보내는(받은) 바이트 그대로 — 다시 직렬화하지 않는다. 키 · 서명은 raw 바이트의 표준 base64.
SPEC 2.3 예시 1 · 2, 2.5 예시 3 값으로 bank/tests/test_interbank_signing.py 가 확인한다.
"""

import base64
import hashlib
import json
import time
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat

ALG = "ed25519"
MAX_SKEW_SECONDS = 300  # 시각 차이 5분(SPEC 2.2)


def generate_keypair() -> tuple[str, str]:
    """(개인키, 공개키) base64. 개인키는 서버 환경 변수(BANK_SIGNING_KEY)에만 둔다."""
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return base64.b64encode(private).decode(), base64.b64encode(public).decode()


def public_key_of(private_key_b64: str) -> str:
    key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(private_key_b64, validate=True))
    return base64.b64encode(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode()


def fingerprint(public_key_b64: str) -> str:
    """sha256(raw 공개키 32바이트)의 16진수 앞 16자(SPEC 2.6)."""
    return hashlib.sha256(base64.b64decode(public_key_b64, validate=True)).hexdigest()[:16]


def _sign(private_key_b64: str, message: bytes) -> str:
    key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(private_key_b64))
    return base64.b64encode(key.sign(message)).decode()


def _verify(public_key_b64: str, message: bytes, signature_b64: str) -> bool:
    try:  # 키 · 서명이 base64 가 아니거나 길이가 틀려도 예외 대신 False
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key_b64, validate=True))
        key.verify(base64.b64decode(signature_b64, validate=True), message)
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


def fresh(ts: str | None, skew: int = MAX_SKEW_SECONDS) -> bool:
    try:
        return abs(int(time.time()) - int(ts)) <= skew  # type: ignore[arg-type]
    except (ValueError, TypeError):
        return False


def sign_request(private_key_b64: str, method: str, path: str, body: bytes, ts: str | None = None) -> dict[str, str]:
    ts = ts or str(int(time.time()))
    msg = f"{ts}\n{method.upper()}\n{path}\n".encode() + body
    return {"X-Timestamp": ts, "X-Signature": _sign(private_key_b64, msg), "X-Signature-Alg": ALG}


def verify_request(public_key_b64: str, ts: str | None, method: str, path: str, body: bytes,
                   signature: str | None) -> bool:
    if not (ts and signature):
        return False
    return fresh(ts) and _verify(public_key_b64, f"{ts}\n{method.upper()}\n{path}\n".encode() + body, signature)


def sign_response(private_key_b64: str, status: int, request_signature: str, body: bytes,
                  ts: str | None = None) -> dict[str, str]:
    ts = ts or str(int(time.time()))
    msg = f"{ts}\n{status}\n{request_signature}\n".encode() + body
    return {"X-Response-Timestamp": ts, "X-Response-Signature": _sign(private_key_b64, msg), "X-Signature-Alg": ALG}


def verify_response(public_key_b64: str, ts: str | None, status: int, request_signature: str, body: bytes,
                    signature: str | None) -> bool:
    if not (ts and signature):
        return False
    return fresh(ts) and _verify(public_key_b64, f"{ts}\n{status}\n{request_signature}\n".encode() + body, signature)


def dumps(payload: dict[str, Any]) -> bytes:
    """보낼 본문 바이트(공백 없음, 한글 그대로 — SPEC 2.3 예시 1 과 같은 꼴)."""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
