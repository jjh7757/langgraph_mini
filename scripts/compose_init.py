"""docker compose(로컬 전용)의 한 번 도는 준비 — 비밀 만들기 + 은행 A 의 허브 셀프 등록(SPEC 3.5).

compose 의 `bank-register` 서비스가 은행 A 이미지 안에서 돈다(bank_server 의 hub_register · signing 을 쓴다).

1) 비밀(처음 한 번, /secrets 볼륨 — 커밋하지 않음): 은행 JWT 비밀 · 은행 서명키(Ed25519) · 은행 관리자 토큰 ·
   에이전트 운영자 토큰.
2) 허브 devserver(같은 네트워크 이름공간의 127.0.0.1:8000)가 뜰 때까지 기다린 뒤, devserver 가 만든 관리자 토큰
   (/hubwork/.env.dev)으로 초대 코드를 받아 셀프 등록 → 응답 서명 · 허브 공개키 지문 확인 → 예치금.
   이미 등록했으면(/secrets/hub.env 가 있음) 건너뛴다.
3) /secrets/bank.env(은행 A 가 source) · /secrets/agent.env(에이전트 웹이 source)를 쓴다.

비밀 값은 출력하지 않는다. 처음부터 다시 하려면 `docker compose down -v`(볼륨 모두 — 허브 DB 와 키가 같이 사라져야
등록이 맞는다).
"""

import json
import secrets
import sys
import time
from pathlib import Path

import httpx

from bank_server.domains.interbank import signing
from bank_server.hub_register import register

SECRETS = Path("/secrets")
HUB_WORK = Path("/hubwork")
HUB_URL = "http://127.0.0.1:8000"
BANK_BASE_URL = "http://127.0.0.1:8001/interbank"  # 허브가 부를 주소 — 같은 이름공간 안이라 127.0.0.1
EXPECTED_CODE = "901"
DEPOSIT = 100_000_000


def read_env(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and not key.startswith("#"):
            out[key.strip()] = value.strip()
    return out


def write_env(path: Path, values: dict[str, str], note: str) -> None:
    path.write_text(f"# {note}\n" + "".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    path.chmod(0o600)


def ensure_generated() -> dict[str, str]:
    path = SECRETS / "generated.env"
    values = read_env(path)
    wanted = {
        "BANK_JWT_SECRET_KEY": lambda: secrets.token_hex(32),
        "BANK_SIGNING_KEY": lambda: signing.generate_keypair()[0],
        "BANK_ADMIN_TOKEN": lambda: secrets.token_urlsafe(32),
        "LANGGRAPH_MINI_OPS_TOKEN": lambda: secrets.token_urlsafe(24),
    }
    made = [k for k in wanted if not values.get(k)]
    for key in made:
        values[key] = wanted[key]()
    if made:
        write_env(path, values, "compose_init.py 가 만든 로컬 전용 비밀 — 커밋하지 않는다")
    print(f"비밀: {'새로 만듦 ' + ', '.join(made) if made else '있던 것 사용'}")
    return values


def wait_hub(timeout: float = 180.0) -> tuple[dict, str]:
    deadline = time.monotonic() + timeout
    while True:
        try:
            hub_key = httpx.get(f"{HUB_URL}/v1/hub-key", timeout=3.0).json()
            admin = read_env(HUB_WORK / ".env.dev").get("ADMIN_TOKEN")
            if admin:
                return hub_key, admin
        except (httpx.HTTPError, ValueError):
            pass
        if time.monotonic() > deadline:
            raise SystemExit("허브 devserver 가 뜨지 않았다(127.0.0.1:8000/v1/hub-key)")
        time.sleep(1.0)


def main() -> int:
    SECRETS.mkdir(parents=True, exist_ok=True)
    generated = ensure_generated()
    hub_key, hub_admin = wait_hub()
    hub_env_path = SECRETS / "hub.env"
    hub_env = read_env(hub_env_path)
    if hub_env.get("BANK_HUB_API_KEY"):
        print(f"허브 등록: 이미 됨(은행 코드 {hub_env.get('BANK_BANK_CODE')}) — 건너뜀")
    else:
        admin_headers = {"X-Admin-Token": hub_admin}
        invite = httpx.post(f"{HUB_URL}/admin/invites", headers=admin_headers, json={"note": "compose bank A"},
                            timeout=10.0).json()["code"]
        status, data, signature_ok = register(HUB_URL, invite, BANK_BASE_URL, "Bank A", generated["BANK_SIGNING_KEY"])
        if status != 201:
            print(f"허브 등록 실패: HTTP {status} {json.dumps({k: v for k, v in data.items() if k != 'api_key'}, ensure_ascii=False)}")
            return 1
        if not signature_ok or signing.fingerprint(data["hub_public_key"]) != hub_key.get("fingerprint"):
            print("허브 응답 서명 · 공개키 지문이 맞지 않는다 — 값을 믿지 않는다(SPEC 2.5 · 2.6)")
            return 2
        if data["bank_code"] != EXPECTED_CODE:
            print(f"은행 코드가 {data['bank_code']} 로 배정됨(기대 {EXPECTED_CODE}) — 허브 BANK_CODE_START 확인")
            return 3
        httpx.post(f"{HUB_URL}/admin/reserve/{EXPECTED_CODE}/deposit", headers=admin_headers,
                   json={"amount": DEPOSIT, "memo": "compose 예치금"}, timeout=10.0).raise_for_status()
        hub_env = {
            "BANK_BANK_CODE": data["bank_code"],
            "BANK_HUB_URL": HUB_URL,
            "BANK_HUB_API_KEY": data["api_key"],
            "BANK_HUB_PUBLIC_KEY": data["hub_public_key"],
        }
        write_env(hub_env_path, hub_env, "허브 셀프 등록 결과 — api_key 는 이 응답에만 있다. 커밋하지 않는다")
        print(f"허브 등록: 은행 코드 {data['bank_code']}, 허브 지문 {hub_key.get('fingerprint')}, 예치금 {DEPOSIT:,}원")

    write_env(SECRETS / "bank.env", {
        "BANK_JWT_SECRET_KEY": generated["BANK_JWT_SECRET_KEY"],
        "BANK_SIGNING_KEY": generated["BANK_SIGNING_KEY"],
        "BANK_ADMIN_TOKEN": generated["BANK_ADMIN_TOKEN"],
        **hub_env,
    }, "은행 A 설정(비밀) — compose 의 bank 서비스가 source")
    write_env(SECRETS / "agent.env", {
        "LANGGRAPH_MINI_OPS_TOKEN": generated["LANGGRAPH_MINI_OPS_TOKEN"],
        "OPS_BANK_ADMIN_TOKEN": generated["BANK_ADMIN_TOKEN"],
        "OPS_HUB_URL": HUB_URL,
        "OPS_HUB_ADMIN_TOKEN": hub_admin,
    }, "에이전트 웹 운영자 화면 설정(비밀) — compose 의 agent 서비스가 source")
    print("설정 파일: /secrets/bank.env · /secrets/agent.env (값은 출력하지 않음)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
