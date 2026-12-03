"""docker compose 스택 확인(LLM 없음) — `docker compose up -d` 뒤 호스트에서:

    uv run python scripts/compose_smoke.py [--bank http://127.0.0.1:18001] [--agent http://127.0.0.1:18080]

확인하는 것
  1) 은행 A API(시드 사용자 로그인)로 같은 은행 이체 · 다른 은행 이체(902 정상 계좌 0001 → 완료, 지연 계좌 0003 →
     처리 중 → 확인 작업이 완료로)
  2) 에이전트 웹 REST(/api/transfer — 화면의 "확인" 버튼과 같은 propose → approve)로 같은 은행 이체 한 건
  3) 운영자 화면 API(/ops/api/trace/{key})가 위 거래를 끝까지 이어 보여 주는지: 은행 A 멱등 기록 · 이체 행 · 거래 내역,
     다른 은행 이체 상태 변화 · 허브 호출 원문(서명), 허브 관리자 API 의 상태 · 증거. 에이전트 REST 건은 승인 카드 ·
     결과까지. 비밀(키 · 토큰)이 화면 데이터에 없는지.
운영자 토큰은 `docker compose exec agent` 로 secrets 볼륨에서 읽어 메모리에만 둔다(출력하지 않음).
돈이 움직인다(시드 계좌 demo-acc-2 에서 몇만 원). 스택을 처음부터 다시 하려면 `docker compose down -v`.
"""

import argparse
import json
import subprocess
import sys
import time
import uuid

import httpx

SEED_PASSWORD = "demo-pass-1234"  # bank_server/seed.py 의 시험용 비밀번호(README 에 적힌 값)


def secret_from_compose(name: str) -> str:
    out = subprocess.run(
        ["docker", "compose", "exec", "-T", "agent", "sh", "-c", f'. /secrets/agent.env && printf %s "${name}"'],
        capture_output=True, text=True, check=True,
    )
    return out.stdout.strip()


def wait(check, timeout: float, what: str):
    deadline = time.monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        if time.monotonic() > deadline:
            raise SystemExit(f"실패: {timeout}초 안에 {what}")
        time.sleep(1.0)


class Checks:
    def __init__(self) -> None:
        self.results: list[tuple[str, bool, str]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.results.append((name, bool(ok), detail))
        print(f"  [{'OK' if ok else '실패'}] {name}" + (f" — {detail}" if detail else ""))
        return bool(ok)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--bank", default="http://127.0.0.1:18001")
    parser.add_argument("--agent", default="http://127.0.0.1:18080")
    args = parser.parse_args(argv)
    c = Checks()
    started = time.monotonic()

    ops_token = secret_from_compose("LANGGRAPH_MINI_OPS_TOKEN")
    secrets_to_hide = [ops_token, secret_from_compose("OPS_BANK_ADMIN_TOKEN"), secret_from_compose("OPS_HUB_ADMIN_TOKEN")]
    bank = httpx.Client(base_url=args.bank, timeout=30.0)
    agent = httpx.Client(base_url=args.agent, timeout=60.0)
    ops = {"X-Ops-Token": ops_token}

    print("0) 살아 있나")
    c.check("은행 A GET /", bank.get("/").json()["data"]["bank_code"] == "901")
    c.check("에이전트 웹 GET /", agent.get("/").json() == {"status": "ok"})
    c.check("운영자 API 토큰 없음 → 401", agent.get("/ops/api/requests").status_code == 401)
    c.check("운영자 API 틀린 토큰 → 403", agent.get("/ops/api/requests", headers={"X-Ops-Token": "x"}).status_code == 403)

    token = bank.post("/v1/users/login", json={"login_id": "demo-user", "password": SEED_PASSWORD}).json()["data"]["access_token"]
    user = {"Authorization": f"Bearer {token}"}

    def accounts() -> dict[str, int]:
        return {a["account_id"]: a["balance"] for a in bank.get("/v1/accounts", headers=user).json()["data"]["accounts"]}

    print("1) 은행 API 로 같은 은행 이체")
    key_in = f"smoke-in-{uuid.uuid4().hex[:10]}"
    before = accounts()
    r = bank.post("/v1/transfers", headers={**user, "Idempotency-Key": key_in},
                  json={"from_account_id": "demo-acc-2", "to_account_id": "demo-acc-1", "amount": 10_000})
    after = accounts()
    c.check("같은 은행 이체 성공", r.status_code in (200, 201), f"HTTP {r.status_code}")
    c.check("잔액 변화 -10,000 / +10,000",
            after["demo-acc-2"] == before["demo-acc-2"] - 10_000 and after["demo-acc-1"] == before["demo-acc-1"] + 10_000)

    print("2) 은행 API 로 다른 은행 이체(902 정상 계좌)")
    key_ok = f"smoke-ok-{uuid.uuid4().hex[:10]}"
    name = bank.post("/v1/interbank/inquiry", headers=user, json={"to_bank": "902", "to_account": "110-123-0001"}).json()
    holder = name["data"]["holder_name"]
    c.check("수취 조회", bool(holder), holder)
    r = bank.post("/v1/interbank/transfers", headers={**user, "Idempotency-Key": key_ok},
                  json={"from_account_id": "demo-acc-2", "to_bank": "902", "to_account": "110-123-0001",
                        "amount": 20_000, "expected_holder_name": holder, "memo": "compose smoke"})
    ok_data = r.json()["data"]
    c.check("완료(COMPLETED)", r.status_code == 200 and ok_data["status"] == "COMPLETED", f"HTTP {r.status_code} {ok_data['status']}")

    print("3) 은행 API 로 다른 은행 이체(902 지연 계좌 0003 → 처리 중 → 완료)")
    key_slow = f"smoke-slow-{uuid.uuid4().hex[:10]}"
    r = bank.post("/v1/interbank/transfers", headers={**user, "Idempotency-Key": key_slow},
                  json={"from_account_id": "demo-acc-2", "to_bank": "902", "to_account": "110-123-0003",
                        "amount": 30_000, "expected_holder_name": holder, "memo": "compose smoke slow"})
    slow = r.json()["data"]
    c.check("처음 응답은 처리 중(202 PENDING)", r.status_code == 202 and slow["status"] == "PENDING",
            f"HTTP {r.status_code} {slow['status']}")
    final = wait(lambda: (d := bank.get(f"/v1/interbank/transfers/{slow['transfer_id']}", headers=user).json()["data"])
                 ["status"] in ("COMPLETED", "FAILED") and d, 90, "지연 이체 확정")
    c.check("확인 작업이 완료로 마무리", final["status"] == "COMPLETED", final["status"])

    print("4) 에이전트 웹 REST 로 같은 은행 이체(propose → approve)")
    r = agent.post("/api/transfer", json={"from_id": "demo-acc-2", "to_id": "demo-acc-1", "amount": 5_000})
    c.check("에이전트 경유 이체", r.status_code == 200, f"HTTP {r.status_code}")
    listed = agent.get("/ops/api/requests?limit=5", headers=ops).json()["requests"]
    agent_key = listed[0]["request_id"] if listed else None
    c.check("운영자 목록에 방금 요청", bool(listed) and listed[0]["action"] == "account.transfer",
            f"{len(listed)}건")

    print("5) 운영자 화면 API 로 이어 보기")
    texts = []

    def trace(key: str) -> dict:
        r = agent.get(f"/ops/api/trace/{key}", headers=ops)
        texts.append(r.text)
        return r.json() if r.status_code == 200 else {"_status": r.status_code}

    t = trace(key_in)
    b = (t.get("bank") or {}).get("data") or {}
    c.check("같은 은행: 멱등 기록 · 이체 행 · 거래 내역 2줄",
            len(b.get("idempotency", [])) == 1 and len(b.get("transfers", [])) == 1 and len(b.get("transactions", [])) == 2)

    t = trace(key_ok)
    ib = ((t.get("bank") or {}).get("data") or {}).get("interbank_transfers", [{}])[0]
    hub = t.get("hub") or {}
    c.check("다른 은행(완료): 상태 변화 SENDING → COMPLETED",
            [e["to"] for e in ib.get("status_events", [])] == ["SENDING", "COMPLETED"])
    c.check("다른 은행(완료): 허브 호출 원문 서명 검증됨 · API 키 가림",
            bool(ib.get("hub_exchanges")) and ib["hub_exchanges"][0]["verified"] is True
            and ib["hub_exchanges"][0]["request_headers"]["X-Api-Key"].endswith("(가림)"))
    c.check("다른 은행(완료): 허브 관리자 API 의 상태 · 증거",
            hub.get("source") == "hub_admin_api" and hub["transfers"][0]["events"][-1]["to"] == "COMPLETED"
            and bool(hub["transfers"][0]["evidence"]), hub.get("source"))

    t = trace(key_slow)
    ib = ((t.get("bank") or {}).get("data") or {}).get("interbank_transfers", [{}])[0]
    c.check("다른 은행(지연): 상태 변화 SENDING → PENDING → COMPLETED",
            [e["to"] for e in ib.get("status_events", [])] == ["SENDING", "PENDING", "COMPLETED"],
            str([e["to"] for e in ib.get("status_events", [])]))

    if agent_key:
        t = trace(agent_key)
        a, o = t.get("approval") or {}, t.get("orchestration") or {}
        bk = ((t.get("bank") or {}).get("data") or {})
        c.check("에이전트 경유: 승인 카드(해시) · 결과 · 은행 멱등 기록",
                bool(a.get("params_hash")) and (a.get("approved") or {}).get("hash_matches") is True
                and o.get("status") == "완료" and len(bk.get("idempotency", [])) == 1)

    joined = "\n".join(texts)
    c.check("화면 데이터에 비밀(운영자 · 은행 관리자 · 허브 관리자 토큰) 없음",
            all(s and s not in joined for s in secrets_to_hide))

    failed = [name for name, ok, _ in c.results if not ok]
    print(f"\n결과: {len(c.results) - len(failed)}/{len(c.results)} 통과, {time.monotonic() - started:.1f}초")
    print(json.dumps({"idempotency_keys": {"same_bank": key_in, "interbank_ok": key_ok, "interbank_slow": key_slow,
                                            "agent_rest": agent_key}}, ensure_ascii=False))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
