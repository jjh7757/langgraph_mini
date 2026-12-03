"""허브 셀프 등록(ClearingHub SPEC 3.5): 초대 코드로 은행 A 를 허브에 등록하고, 받은 값을 설정 줄로 출력한다.

    uv run python -m bank_server.hub_register --gen-key        (키 쌍만 만들기)
    uv run python -m bank_server.hub_register --invite inv_… --base-url http://127.0.0.1:8001/interbank \\
        [--hub-url http://127.0.0.1:8000] [--name "Bank A"] [--hub-fingerprint <초대 문구의 지문>] [--json]

- 이 은행의 Ed25519 개인키는 BANK_SIGNING_KEY(환경 변수 · bank/.env)를 쓴다. 없으면 새로 만들어 함께 출력한다.
- 등록 전에 base_url 의 서버(이 은행)가 그 개인키 · 허브 공개키로 떠 있어야 ping.ok 가 true 다. 허브 공개키는
  등록 응답으로 처음 받으므로, 처음에는 ping.ok 가 false 일 수 있다 — 출력한 줄을 넣고 은행을 다시 띄운 뒤
  허브 `POST /v1/me/ping` 으로 확인한다(README "허브에 연결하기").
- 응답의 hub_public_key 로 지문을 직접 계산해 --hub-fingerprint 와 맞춰 보고(SPEC 2.6), 응답 서명도 그 키로 검증한다
  (요청에 서명이 없으므로 request_signature 는 ""). 둘 중 하나라도 틀리면 값을 출력하지 않고 끝낸다(종료 코드 2).
- 출력: bank/.env 에 넣을 줄(BANK_BANK_CODE · BANK_HUB_URL · BANK_HUB_API_KEY · BANK_HUB_PUBLIC_KEY ·
  BANK_SIGNING_KEY). **api_key 는 이 응답에만 있다.** 저장소에 커밋하지 않는다.
"""

import argparse
import json
import os
import sys

import httpx

from bank_server.domains.interbank import signing


def register(hub_url: str, invite: str, base_url: str, name: str, signing_key: str) -> tuple[int, dict, bool]:
    payload = {"invite_code": invite, "name": name, "base_url": base_url, "public_key": signing.public_key_of(signing_key)}
    body = signing.dumps(payload)
    res = httpx.post(
        hub_url.rstrip("/") + "/v1/banks/register",
        content=body,
        headers={"Content-Type": "application/json"},
        timeout=20.0,
    )
    try:
        data = res.json()
    except ValueError:
        data = {}
    hub_key = data.get("hub_public_key") if isinstance(data, dict) else None
    signature_ok = bool(hub_key) and signing.verify_response(
        hub_key,
        res.headers.get("x-response-timestamp"),
        res.status_code,
        "",
        res.content,
        res.headers.get("x-response-signature"),
    )
    return res.status_code, data, signature_ok


def _from_dotenv(name: str) -> str | None:
    """bank/.env(현재 폴더)의 값. 앱 설정(Settings)은 DB 설정까지 요구해 여기서는 그 줄만 읽는다."""
    try:
        lines = open(".env", encoding="utf-8").read().splitlines()
    except OSError:
        return None
    for line in lines:
        key, sep, value = line.strip().partition("=")
        if sep and key.strip() == name and value.strip():
            return value.strip()
    return None


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="은행 A 를 ClearingHub 에 셀프 등록한다(SPEC 3.5)")
    parser.add_argument("--gen-key", action="store_true",
                        help="등록하지 않고 새 Ed25519 키 쌍만 만들어 출력(BANK_SIGNING_KEY 와 공개키 · 지문)")
    parser.add_argument("--invite", help="허브 관리자가 준 초대 코드 inv_…")
    parser.add_argument("--base-url", help="허브가 부를 주소, 예: http://127.0.0.1:8001/interbank")
    parser.add_argument("--hub-url", default=os.environ.get("BANK_HUB_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--name", default="Bank A", help="은행 이름(참가 은행 사이에서 유일)")
    parser.add_argument("--hub-fingerprint", default=None, help="초대 문구의 허브 공개키 지문(맞춰 본다)")
    parser.add_argument("--json", action="store_true", help="결과를 JSON 한 줄로(시험 · 스크립트용)")
    args = parser.parse_args(argv)

    if args.gen_key:
        private, public = signing.generate_keypair()
        print("# 새 키 쌍 — 개인키는 bank/.env 에만(커밋 금지), 공개키는 등록 때 이 스크립트가 보낸다")
        print(f"BANK_SIGNING_KEY={private}")
        print(f"# 공개키 {public} · 지문 {signing.fingerprint(public)}")
        return 0
    if not (args.invite and args.base_url):
        parser.error("--invite 와 --base-url 이 필요합니다(키만 만들려면 --gen-key)")

    signing_key = os.environ.get("BANK_SIGNING_KEY") or _from_dotenv("BANK_SIGNING_KEY")
    generated = signing_key is None
    if generated:
        signing_key = signing.generate_keypair()[0]

    status, data, signature_ok = register(args.hub_url, args.invite, args.base_url, args.name, signing_key)
    if status != 201:
        print(f"등록 실패: HTTP {status} {json.dumps(data, ensure_ascii=False)}", file=sys.stderr)
        return 1
    hub_key = data["hub_public_key"]
    computed = signing.fingerprint(hub_key)
    if not signature_ok:
        print("허브 응답 서명이 맞지 않습니다 — 값을 믿지 않습니다(SPEC 2.5).", file=sys.stderr)
        return 2
    if args.hub_fingerprint and computed != args.hub_fingerprint:
        print(f"허브 공개키 지문이 다릅니다(계산 {computed}, 초대 문구 {args.hub_fingerprint}).", file=sys.stderr)
        return 2

    env = {
        "BANK_BANK_CODE": data["bank_code"],
        "BANK_HUB_URL": args.hub_url.rstrip("/"),
        "BANK_HUB_API_KEY": data["api_key"],
        "BANK_HUB_PUBLIC_KEY": hub_key,
        "BANK_SIGNING_KEY": signing_key,
    }
    if args.json:
        print(json.dumps({"env": env, "hub_fingerprint": computed, "ping": data.get("ping"),
                          "net_debit_cap": data.get("net_debit_cap"), "generated_key": generated}, ensure_ascii=False))
        return 0
    print(f"# 등록됨: 은행 코드 {data['bank_code']}, 허브 지문 {computed}"
          + ("" if args.hub_fingerprint else " (--hub-fingerprint 로 초대 문구의 지문과 맞춰 보세요)"))
    print(f"# ping: {json.dumps(data.get('ping'), ensure_ascii=False)}")
    print("# 아래 줄을 bank/.env 에 넣고 은행을 다시 띄운다(커밋하지 말 것). api_key 는 이 응답에만 있다.")
    for key, value in env.items():
        print(f"{key}={value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
