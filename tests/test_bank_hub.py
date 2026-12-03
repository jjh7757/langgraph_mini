"""3단계 끝 조건 시험 — 은행 A + 로컬 ClearingHub(devserver: 허브 + SimBank 902)를 실제로 띄워 돌린다(LLM 없음).

BANK_HUB_TEST=1 일 때만 돈다(없으면 전부 건너뜀). 픽스처가 하는 일:
  1) clearing-hub 의 devserver 를 빈 포트 · 임시 폴더(SQLite 허브 DB, .env.dev)로 띄운다. 허브 재확인 간격 ·
     받는 은행 타임아웃 · SimBank 지연을 짧게(RETRY_INTERVAL_SECONDS · RECEIVER_TIMEOUT_SECONDS · SIM_DELAY_SECONDS),
     셀프 등록 코드는 901 부터(BANK_CODE_START), SimBank 장부는 파일(SIM_DB_PATH — 입금 횟수를 센다).
  2) 은행 A DB(BANK_HUB_TEST_DATABASE_URL, 기본 …:55432/bank_hub_test)를 비우고 alembic upgrade.
  3) devserver 의 관리자 토큰(.env.dev)으로 초대 코드를 받아 `bank_server.hub_register` 로 셀프 등록하고 예치금을 넣는다.
  4) 은행 A uvicorn 을 띄운다. 은행 → 허브 호출은 이 시험 프로세스 안의 "장애 주입 프록시"를 거친다(허브 5xx 흉내).
  5) 끝나면 모든 프로세스 · 프록시를 끈다.

장면 3 · 4 는 정해진 tool call 을 내는 가짜 LLM 으로 그래프 전체(build_graph)를 돌린다.
"""

import base64
import json
import os
import secrets
import socket
import sqlite3
import subprocess
import threading
import time
import uuid
from pathlib import Path

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Command

pytestmark = pytest.mark.skipif(
    not os.environ.get("BANK_HUB_TEST"), reason="BANK_HUB_TEST not set — 허브 연결 시험(3단계)은 건너뜀"
)

ROOT = Path(__file__).resolve().parents[1]
BANK_DIR = ROOT / "bank"
HUB_DIR = Path(os.environ.get("CLEARING_HUB_DIR", str(ROOT.parent / "clearing-hub")))
BANK_DB_URL = os.environ.get(
    "BANK_HUB_TEST_DATABASE_URL", "postgresql+asyncpg://postgres@127.0.0.1:55432/bank_hub_test"
)
HOST = "127.0.0.1"
SEED_TOTAL = 500_000 + 2_000_000 + 300_000 + 1_200_000  # 시드 S0 의 사용자 계좌 합(bank/seed.py)
ACC1, ACC2, ACC4 = "demo-acc-1", "demo-acc-2", "demo-acc-4"
OK_ACCOUNT, NO_ACCOUNT, SLOW_ACCOUNT = "110-123-0001", "110-123-0002", "110-123-0003"  # SimBank 끝자리 시나리오


# ── SPEC 2.2 · 2.5 서명(시험 쪽 — 은행 A 명의 요청 · 허브 명의 응답을 만들 때) ─────────────


def _sign(private_key_b64: str, message: bytes) -> str:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(private_key_b64))
    return base64.b64encode(key.sign(message)).decode()


def sign_request(key: str, method: str, path: str, body: bytes) -> dict[str, str]:
    ts = str(int(time.time()))
    return {"X-Timestamp": ts, "X-Signature": _sign(key, f"{ts}\n{method}\n{path}\n".encode() + body),
            "X-Signature-Alg": "ed25519"}


def sign_response(key: str, status: int, request_signature: str, body: bytes) -> dict[str, str]:
    ts = str(int(time.time()))
    return {"x-response-timestamp": ts,
            "x-response-signature": _sign(key, f"{ts}\n{status}\n{request_signature}\n".encode() + body),
            "x-signature-alg": "ed25519"}


def dumps(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()


# ── 도우미 ────────────────────────────────────────────────────────────


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


def wait_until(check, timeout: float = 30.0, interval: float = 0.3, what: str = "조건"):
    deadline = time.monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"{timeout}초 안에 {what}이(가) 되지 않음")
        time.sleep(interval)


def _venv_python(project: Path) -> Path:
    import shutil

    subprocess.run([shutil.which("uv") or "uv", "sync", "--quiet"], cwd=project, check=True)
    for candidate in (project / ".venv" / "Scripts" / "python.exe", project / ".venv" / "bin" / "python"):
        if candidate.exists():
            return candidate
    raise RuntimeError(f"{project}/.venv 의 python 을 찾지 못함")


def _clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("BANK_", "SIM_", "HUB_"))}
    for key in ("VIRTUAL_ENV", "DATABASE_URL", "ADMIN_TOKEN", "REDIS_URL"):
        env.pop(key, None)
    env["PYTHONIOENCODING"] = "utf-8"
    env.update(extra)
    return env


class Proc:
    """하위 프로세스 하나(로그는 파일로). stop() 은 끝날 때까지 기다린다."""

    def __init__(self, name: str, args: list[str], cwd: Path, env: dict[str, str], log_dir: Path) -> None:
        self.name, self.args, self.cwd, self.env, self.log_dir = name, args, cwd, env, log_dir
        self.process: subprocess.Popen | None = None
        self.runs = 0

    def start(self, **extra_env: str) -> None:
        self.runs += 1
        self.log_path = self.log_dir / f"{self.name}-{self.runs}.log"
        self._log = open(self.log_path, "wb")
        self.process = subprocess.Popen(self.args, cwd=self.cwd, env={**self.env, **extra_env},
                                        stdout=self._log, stderr=subprocess.STDOUT)

    def alive(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def log(self) -> str:
        return self.log_path.read_text(encoding="utf-8", errors="replace")

    def stop(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=15)
        if self.process is not None:
            self._log.close()
        self.process = None


def _wait_http(proc: Proc, url: str, timeout: float = 60.0) -> None:
    def ok():
        if not proc.alive():
            raise RuntimeError(f"{proc.name} 가 바로 꺼짐:\n{proc.log()[-3000:]}")
        try:
            return httpx.get(url, timeout=1.0).status_code == 200
        except httpx.HTTPError:
            return False

    wait_until(ok, timeout, 0.2, f"{proc.name} 시작")


class FaultProxy:
    """은행 A → 허브 사이의 장애 주입 프록시(이 시험 프로세스 안, uvicorn 스레드).

    - fail(method, path, mode, times): 그 요청에 장애를 준다. mode "before" = 허브에 보내지 않고 503,
      "after" = 허브에 보내 처리시킨 뒤 응답을 버리고 503(응답 유실 — 은행은 결과를 모른다).
    - inquiry_override[to_account] = 이름: 수취 조회를 허브 대신 답한다(허브 개인키로 응답 서명 — 시험 환경의 키).
      "조회할 때는 계좌가 있었는데 보낼 때는 없어진" 경쟁 상황을 끝자리 시나리오(0002)로 만들 때만 쓴다.
    그 밖에는 바이트 · 헤더를 그대로 넘긴다(서명은 그대로 맞는다)."""

    def __init__(self, target: str, hub_private_key: str) -> None:
        self.target, self.hub_key = target, hub_private_key
        self.faults: list[tuple[str, str, str]] = []
        self.inquiry_override: dict[str, str] = {}
        self.calls: list[tuple[str, str, int]] = []
        self.lock = threading.Lock()

    def fail(self, method: str, path: str, mode: str, times: int = 1) -> None:
        with self.lock:
            self.faults += [(method, path, mode)] * times

    def _take_fault(self, method: str, path: str) -> str | None:
        with self.lock:
            for i, (m, p, mode) in enumerate(self.faults):
                if m == method and p == path:
                    del self.faults[i]
                    return mode
        return None

    async def app(self, scope, receive, send):
        if scope["type"] != "http":
            return
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        method, path = scope["method"], scope["path"]
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}

        async def reply(status: int, content: bytes, extra: dict[str, str] | None = None):
            hdrs = [(b"content-type", b"application/json"), (b"content-length", str(len(content)).encode())]
            hdrs += [(k.encode(), v.encode()) for k, v in (extra or {}).items()]
            self.calls.append((method, path, status))
            await send({"type": "http.response.start", "status": status, "headers": hdrs})
            await send({"type": "http.response.body", "body": content})

        if path == "/v1/inquiry" and self.inquiry_override:
            data = json.loads(body)
            if data.get("to_account") in self.inquiry_override:
                content = dumps({**data, "holder_name": self.inquiry_override[data["to_account"]]})
                return await reply(200, content, sign_response(self.hub_key, 200, headers.get("x-signature", ""), content))
        fault = self._take_fault(method, path)
        if fault == "before":
            return await reply(503, b'{"error":"INTERNAL_ERROR","message":"proxy"}')
        forward = {k: v for k, v in headers.items() if k not in ("host", "content-length")}
        async with httpx.AsyncClient(base_url=self.target, timeout=30.0) as client:
            res = await client.request(method, path, content=body, headers=forward)
        if fault == "after":
            return await reply(503, b"")
        keep = {k: v for k, v in res.headers.items()
                if k.lower() not in ("content-length", "transfer-encoding", "connection", "content-encoding",
                                     "content-type", "date", "server")}
        return await reply(res.status_code, res.content, keep)


class HubEnv:
    def __init__(self, **kw):
        self.__dict__.update(kw)

    # ── 은행 A API(사용자 JWT) ──
    def token(self, user: str = "demo-user") -> str:
        if user not in self._tokens:
            r = httpx.post(f"{self.bank_url}/v1/users/login", json={"login_id": user, "password": "demo-pass-1234"})
            r.raise_for_status()
            self._tokens[user] = r.json()["data"]["access_token"]
        return self._tokens[user]

    def bank(self, method: str, path: str, *, user: str = "demo-user", key: str | None = None, **kw) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self.token(user)}"}
        if key:
            headers["Idempotency-Key"] = key
        return httpx.request(method, f"{self.bank_url}{path}", headers=headers, timeout=60.0, **kw)

    def balances(self) -> dict[str, int]:
        return httpx.get(f"{self.bank_url}/v1/_test/snapshot").json()["data"]["accounts"]

    def ledger(self) -> dict:
        return httpx.get(f"{self.bank_url}/v1/_test/interbank/ledger").json()["data"]

    def worker(self, enabled: bool) -> None:
        httpx.post(f"{self.bank_url}/v1/_test/interbank/worker", json={"enabled": enabled}).raise_for_status()

    def interbank(self, transfer_id: str) -> dict:
        r = self.bank("GET", f"/v1/interbank/transfers/{transfer_id}")
        r.raise_for_status()
        return r.json()["data"]

    def wait_final(self, transfer_id: str, timeout: float = 40.0) -> dict:
        return wait_until(lambda: (d := self.interbank(transfer_id))["status"] in ("COMPLETED", "FAILED") and d,
                          timeout, 0.5, f"이체 {transfer_id} 확정")

    # ── 허브 · SimBank ──
    def hub_admin(self, method: str, path: str, **kw) -> httpx.Response:
        return httpx.request(method, f"{self.hub_url}{path}", headers={"X-Admin-Token": self.admin_token},
                             timeout=30.0, **kw)

    def hub_transfers(self) -> dict[str, dict]:
        r = self.hub_admin("GET", "/admin/transfers", params={"limit": 500})
        r.raise_for_status()
        return {t["transfer_id"]: t for t in r.json()}

    def hub_signed(self, method: str, path: str, payload: dict | None = None) -> httpx.Response:
        """은행 A 명의로 허브를 부른다(셀프 시험 3.7)."""
        body = dumps(payload) if payload is not None else b""
        headers = {"X-Bank-Code": self.bank_code, "X-Api-Key": self.api_key, "Content-Type": "application/json",
                   **sign_request(self.signing_key, method, path, body)}
        return httpx.request(method, f"{self.hub_url}{path}", content=body, headers=headers, timeout=30.0)

    def sim_deposits(self, transfer_id: str) -> int:
        with sqlite3.connect(self.sim_db, timeout=10) as conn:
            return conn.execute(
                "SELECT count(*) FROM transactions WHERE transfer_id = ? AND direction = 'IN'", (transfer_id,)
            ).fetchone()[0]

    def bank_received(self, transfer_id: str) -> int:
        import psycopg

        with psycopg.connect(self.bank_dsn) as conn:
            return conn.execute(
                "SELECT count(*) FROM transactions WHERE interbank_transfer_id = %s AND transaction_type = 'TRANSFER_IN'",
                (transfer_id,),
            ).fetchone()[0]

    def bank_sql(self, sql: str, *args):
        import psycopg

        with psycopg.connect(self.bank_dsn) as conn:
            return conn.execute(sql, args).fetchall()

    # ── 에이전트(은행 백엔드 Orchestration) ──
    def agent(self):
        from langgraph_mini.bankapi.assembly import assemble_bank_orchestration, seed_login_session_provider
        from langgraph_mini.bankapi.client import BankClient
        from langgraph_mini.orchestration.completed_repository import MemoryCompletedRequestRepository
        from langgraph_mini.orchestration.followups import FollowupService, MemoryFollowupRepository
        from langgraph_mini.orchestration.pending_repository import MemoryPendingRepository

        client = BankClient(self.bank_url)
        repo = MemoryFollowupRepository()
        orchestration = assemble_bank_orchestration(
            client=client,
            session_provider=seed_login_session_provider(client),
            pending_repo=MemoryPendingRepository(),
            completed_repo=MemoryCompletedRequestRepository(),
            followup_repo=repo,
        )
        return orchestration, FollowupService(orchestration, repo)


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    import psycopg

    work = tmp_path_factory.mktemp("bank_hub")
    hub_port, sim_port, bank_port, proxy_port = free_port(), free_port(), free_port(), free_port()
    hub_url, bank_url = f"http://{HOST}:{hub_port}", f"http://{HOST}:{bank_port}"
    sim_db, sim_password = work / "simbank.db", secrets.token_urlsafe(12)
    procs: list[Proc] = []
    proxy_server = proxy_thread = None
    try:
        # 1) 로컬 허브 + SimBank(902). .env.dev · dev_hub.db 는 임시 폴더(work)에 생긴다
        hub_python = _venv_python(HUB_DIR)
        devserver = Proc(
            "devserver",
            [str(hub_python), "-m", "clearing_hub.devserver", "--hub-port", str(hub_port), "--sim-port", str(sim_port)],
            work,
            _clean_env(RETRY_INTERVAL_SECONDS="1", RECEIVER_TIMEOUT_SECONDS="1", SIM_DELAY_SECONDS="3",
                       BANK_CODE_START="901", SIM_DB_PATH=str(sim_db), SIM_UI_PASSWORD=sim_password),
            work,
        )
        procs.append(devserver)
        devserver.start()
        _wait_http(devserver, f"{hub_url}/v1/hub-key")
        _wait_http(devserver, f"http://{HOST}:{sim_port}/health")
        dev_env = dict(line.split("=", 1) for line in (work / ".env.dev").read_text(encoding="utf-8").splitlines()
                       if "=" in line and not line.startswith("#"))
        admin_token, hub_private_key = dev_env["ADMIN_TOKEN"], dev_env["HUB_SIGNING_KEY"]
        hub_key = httpx.get(f"{hub_url}/v1/hub-key").json()

        # 2) 은행 A DB(새 이름) 비우고 마이그레이션
        dsn = BANK_DB_URL.replace("postgresql+asyncpg://", "postgresql://", 1)
        db_name = dsn.rsplit("/", 1)[1]
        with psycopg.connect(dsn.rsplit("/", 1)[0] + "/postgres", autocommit=True, connect_timeout=5) as admin:
            if admin.execute("SELECT 1 FROM pg_database WHERE datname = %s", (db_name,)).fetchone() is None:
                admin.execute(f'CREATE DATABASE "{db_name}"')
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("DROP SCHEMA public CASCADE")
            conn.execute("CREATE SCHEMA public")
        bank_python = _venv_python(BANK_DIR)
        jwt_secret = secrets.token_hex(32)
        base_env = _clean_env(BANK_DATABASE_URL=BANK_DB_URL, BANK_JWT_SECRET_KEY=jwt_secret)
        subprocess.run([str(bank_python), "-m", "alembic", "upgrade", "head"], cwd=BANK_DIR, env=base_env, check=True)

        # 3) 셀프 등록(SPEC 3.5) — 초대 코드는 관리자 토큰으로, 지문은 GET /v1/hub-key 와 맞춰 본다
        invite = httpx.post(f"{hub_url}/admin/invites", headers={"X-Admin-Token": admin_token},
                            json={"note": "bank-a-test"}).json()["code"]
        reg = subprocess.run(
            [str(bank_python), "-m", "bank_server.hub_register", "--invite", invite,
             "--base-url", f"{bank_url}/interbank", "--hub-url", hub_url, "--name", "Bank A",
             "--hub-fingerprint", hub_key["fingerprint"], "--json"],
            cwd=work, env=base_env, capture_output=True, text=True, encoding="utf-8", check=True,
        )
        registered = json.loads(reg.stdout.strip().splitlines()[-1])
        reg_env = registered["env"]
        bank_code = reg_env["BANK_BANK_CODE"]
        deposit = httpx.post(f"{hub_url}/admin/reserve/{bank_code}/deposit", headers={"X-Admin-Token": admin_token},
                             json={"amount": 100_000_000, "memo": "시험 예치금"})
        deposit.raise_for_status()

        # 4) 장애 주입 프록시 + 은행 A
        import uvicorn

        proxy = FaultProxy(hub_url, hub_private_key)
        proxy_server = uvicorn.Server(uvicorn.Config(proxy.app, host=HOST, port=proxy_port, log_level="warning",
                                                     interface="asgi3", lifespan="off"))
        proxy_thread = threading.Thread(target=proxy_server.run, daemon=True)
        proxy_thread.start()
        wait_until(lambda: proxy_server.started, 10, 0.1, "프록시 시작")

        bank = Proc(
            "bank",
            [str(bank_python), "-m", "uvicorn", "bank_server.main:app", "--host", HOST, "--port", str(bank_port)],
            work,
            {**base_env, **reg_env, "BANK_HUB_URL": f"http://{HOST}:{proxy_port}", "BANK_ENABLE_TEST_ENDPOINTS": "1",
             "BANK_INTERBANK_WORKER_INTERVAL_SECONDS": "1", "BANK_INTERBANK_SENDING_GRACE_SECONDS": "1",
             "BANK_HUB_TIMEOUT_SECONDS": "8"},
            work,
        )
        procs.append(bank)
        bank.start()
        _wait_http(bank, f"{bank_url}/")
        httpx.post(f"{bank_url}/v1/_test/reset", json={"scenario": "S0"}).raise_for_status()
        ping = httpx.post(f"{hub_url}/admin/banks/{bank_code}/ping", headers={"X-Admin-Token": admin_token}).json()
        assert ping["ok"] is True, ping  # 허브 → 은행 A: 서명 검증 · 응답 서명 정상

        yield HubEnv(
            hub_url=hub_url, sim_url=f"http://{HOST}:{sim_port}", bank_url=bank_url, bank_proc=bank,
            bank_code=bank_code, api_key=reg_env["BANK_HUB_API_KEY"], signing_key=reg_env["BANK_SIGNING_KEY"],
            admin_token=admin_token, proxy=proxy, sim_db=str(sim_db), sim_password=sim_password,
            bank_dsn=dsn, registered=registered, _tokens={},
        )
    finally:
        for proc in reversed(procs):
            proc.stop()
        if proxy_server is not None:
            proxy_server.should_exit = True
            proxy_thread.join(timeout=15)  # serve() 가 소켓을 닫고 끝날 때까지


# 장면 3 · 4 의 가짜 LLM ───────────────────────────────────────────────────


class FakeLLM:
    def __init__(self, responses):
        self._responses = list(responses)

    def bind_tools(self, tools):
        self.tool_names = [t.name for t in tools]
        return self

    def invoke(self, messages):
        return self._responses.pop(0)


class FakeConfirmation:
    def with_structured_output(self, schema):
        from langgraph_mini.agent.confirmation import ConfirmationDecision

        class _Approve:
            def invoke(self, prompt):
                return ConfirmationDecision(action="approve")

        return _Approve()


def _scene(to_account: str, amount: int, holder: str, final_text: str, call_prefix: str):
    return [
        AIMessage(content="", tool_calls=[{"name": "inquire_recipient", "id": f"{call_prefix}-q",
                                           "args": {"to_bank": "902", "to_account": to_account}}]),
        AIMessage(content="", tool_calls=[{"name": "transfer_to_other_bank", "id": f"{call_prefix}-t",
                                           "args": {"from_id": ACC2, "to_bank": "902", "to_account": to_account,
                                                    "amount": amount, "holder_name": holder}}]),
        AIMessage(content=final_text),
    ]


def _tool_text(messages, call_id: str) -> str:
    return next(m.content for m in messages if isinstance(m, ToolMessage) and m.tool_call_id == call_id)


# ── 장면 3 · 4 ────────────────────────────────────────────────────────


def test_scene3_inquiry_name_on_card_then_completed(env):
    from langgraph_mini.agent.graph import build_graph

    orchestration, _ = env.agent()
    before = env.balances()
    call = f"s3-{uuid.uuid4().hex[:8]}"
    llm = FakeLLM(_scene(OK_ACCOUNT, 50_000, "김철수", "김철수님께 5만 원 보냈습니다.", call))
    app = build_graph(llm, orchestration, FakeConfirmation())
    assert {"inquire_recipient", "transfer_to_other_bank"} <= set(llm.tool_names)
    config = {"configurable": {"thread_id": call, "requester_id": "demo-user"}}

    result = app.invoke({"messages": [HumanMessage(content="철수한테 902은행 110-123-0001로 5만 원 보내 줘")]},
                        config=config)
    assert json.loads(_tool_text(result["messages"], f"{call}-q"))["holder_name"] == "김철수"
    card = result["__interrupt__"][0].value  # 승인 카드: 은행 · 계좌 · 받는 사람 이름 · 금액
    assert card["card"] == {"받는 은행": "902", "받는 계좌": OK_ACCOUNT, "받는 사람": "김철수", "금액": 50_000,
                            "출금 계좌": ACC2}
    assert "902은행 110-123-0001 받는 사람 김철수, 50,000원" in card["message"]
    assert env.balances() == before  # 승인 전에는 돈이 안 움직임

    result = app.invoke(Command(resume="응 진행해"), config=config)
    text = _tool_text(result["messages"], f"{call}-t")
    assert text.startswith("완료"), text
    transfer_id = json.loads(text.split(": ", 1)[1])["transfer_id"]
    assert result["messages"][-1].content == "김철수님께 5만 원 보냈습니다."
    after = env.balances()
    assert after[ACC2] == before[ACC2] - 50_000
    assert env.interbank(transfer_id)["status"] == "COMPLETED"
    assert env.sim_deposits(transfer_id) == 1
    assert env.hub_transfers()[transfer_id]["status"] == "COMPLETED"


def test_scene4_slow_receiver_says_processing_then_one_followup(env):
    from langgraph_mini.agent.graph import build_graph, deliver_followups

    orchestration, followups = env.agent()
    env.worker(False)  # 은행 확인 작업을 멈춰 "처리 중"을 붙잡아 둔다
    try:
        before = env.balances()
        call = f"s4-{uuid.uuid4().hex[:8]}"
        llm = FakeLLM(_scene(SLOW_ACCOUNT, 30_000, "김철수", "처리 중입니다. 확정되면 알려 드릴게요.", call))
        app = build_graph(llm, orchestration, FakeConfirmation())
        config = {"configurable": {"thread_id": call, "requester_id": "demo-user"}}
        app.invoke({"messages": [HumanMessage(content="철수한테 902은행 110-123-0003으로 3만 원 보내 줘")]},
                   config=config)
        result = app.invoke(Command(resume="응"), config=config)
        text = _tool_text(result["messages"], f"{call}-t")
        assert text.startswith("처리 중 — 완료 아님"), text
        assert "완료라고 말하지" in text or "'완료'라고 말하지" in text
        transfer_id = json.loads(text.split(": ", 1)[1])["transfer_id"]
        history = orchestration.get_history(call)
        assert history[0].status.name == "PROCESSING" and history[0].result.pending
        assert history[0].result.success is False and history[0].result.status.name == "PENDING"
        assert env.interbank(transfer_id)["status"] == "PENDING"
        assert env.balances()[ACC2] == before[ACC2] - 30_000  # 되돌리지 않음
        assert deliver_followups(app, config, followups) == []  # 아직 확정 전
    finally:
        env.worker(True)

    env.wait_final(transfer_id)
    messages = wait_until(lambda: deliver_followups(app, config, followups), 30, 0.5, "후속 메시지")
    assert messages == [f"[후속 안내] 앞서 처리 중이던 902은행 {SLOW_ACCOUNT} 김철수님께 보낸 30,000원 이체가 완료되었습니다."]
    assert deliver_followups(app, config, followups) == []  # 두 번 확인해도 한 번
    assert followups.check(call) == []
    state = app.get_state(config).values["messages"]
    assert [m.content for m in state if isinstance(m, AIMessage)].count(messages[0]) == 1
    assert orchestration.get_history(call)[0].status.name == "EXECUTED"
    assert env.sim_deposits(transfer_id) == 1
    assert env.balances()[ACC2] == before[ACC2] - 30_000


# ── 실패 · 장애 ──────────────────────────────────────────────────────


def test_receiver_account_missing_fails_and_refunds_with_reason(env):
    """끝자리 0002(계좌 없음). 수취 조회에서 바로 막히므로, "조회 때는 있었는데 보낼 때는 없어진" 경우를 프록시가
    수취 조회만 대신 답해 만든다 → 허브 404 + status FAILED → 은행이 되돌림, 에이전트는 사유 안내."""
    orchestration, _ = env.agent()
    before = env.balances()
    env.proxy.inquiry_override[NO_ACCOUNT] = "김철수"
    try:
        request_id = f"fail-{uuid.uuid4().hex[:8]}"
        params = {"from_id": ACC2, "to_bank": "902", "to_account": NO_ACCOUNT, "amount": 40_000, "holder_name": "김철수"}
        orchestration.propose("interbank.transfer", params, "demo-user", "t-fail", request_id)
        result = orchestration.approve(request_id)
    finally:
        env.proxy.inquiry_override.clear()
    assert result.success is False and result.error_type == "InterbankTransferFailedError"
    assert "받는 계좌를 찾을 수 없습니다" in result.error_message and "되돌렸습니다" in result.error_message
    assert env.balances()[ACC2] == before[ACC2]
    rows = env.bank_sql("SELECT transfer_id, status, fail_code FROM interbank_transfers WHERE to_account = %s",
                        NO_ACCOUNT)
    assert len(rows) == 1 and rows[0][1] == "FAILED" and rows[0][2] == "ACCOUNT_NOT_FOUND"
    assert env.sim_deposits(rows[0][0]) == 0


def test_hub_5xx_is_not_refunded_and_resent_with_same_id(env):
    before = env.balances()
    # (가) 허브가 처리했는데 응답이 5xx 로 사라짐 → 은행이 같은 transfer_id 로 바로 다시 보냄
    env.proxy.fail("POST", "/v1/transfers", "after", 1)
    r = env.bank("POST", "/v1/interbank/transfers", key=uuid.uuid4().hex,
                 json={"from_account_id": ACC2, "to_bank": "902", "to_account": OK_ACCOUNT, "amount": 11_000,
                       "expected_holder_name": "김철수"})
    assert r.status_code == 200 and r.json()["data"]["status"] == "COMPLETED", r.text
    tid = r.json()["data"]["transfer_id"]
    assert env.sim_deposits(tid) == 1
    assert env.bank_sql("SELECT hub_attempts FROM interbank_transfers WHERE transfer_id = %s", tid)[0][0] == 2

    # (나) 다시 보내도 계속 5xx → 되돌리지 않고 PENDING → 확인 작업(3.4 404 → 같은 id 로 POST)이 마무리
    env.worker(False)
    try:
        env.proxy.fail("POST", "/v1/transfers", "before", 3)
        r = env.bank("POST", "/v1/interbank/transfers", key=uuid.uuid4().hex,
                     json={"from_account_id": ACC2, "to_bank": "902", "to_account": OK_ACCOUNT, "amount": 12_000,
                           "expected_holder_name": "김철수"})
        assert r.status_code == 202 and r.json()["data"]["status"] == "PENDING", r.text
        tid2 = r.json()["data"]["transfer_id"]
        assert env.balances()[ACC2] == before[ACC2] - 23_000  # 되돌리지 않음
        assert tid2 not in env.hub_transfers()
    finally:
        env.worker(True)
    assert env.wait_final(tid2)["status"] == "COMPLETED"
    assert env.sim_deposits(tid2) == 1
    assert env.balances()[ACC2] == before[ACC2] - 23_000


def test_crash_after_debit_before_hub_call_is_finished_by_restarted_worker(env):
    before = env.balances()
    env.bank_proc.stop()
    env.bank_proc.start(BANK_TEST_CRASH_AFTER_DEBIT="1")
    _wait_http(env.bank_proc, f"{env.bank_url}/")
    key = uuid.uuid4().hex
    body = {"from_account_id": ACC2, "to_bank": "902", "to_account": OK_ACCOUNT, "amount": 13_000,
            "expected_holder_name": "김철수"}
    with pytest.raises(httpx.HTTPError):  # 응답 전에 은행이 죽음
        env.bank("POST", "/v1/interbank/transfers", key=key, json=body)
    wait_until(lambda: not env.bank_proc.alive(), 10, 0.2, "은행 프로세스 종료")
    rows = env.bank_sql("SELECT transfer_id, status FROM interbank_transfers WHERE idempotency_key = %s", key)
    assert len(rows) == 1 and rows[0][1] == "SENDING"
    tid = rows[0][0]
    assert tid not in env.hub_transfers()  # 허브는 아직 모름

    env.bank_proc.stop()
    env.bank_proc.start()  # 다시 켜면 확인 작업이 SENDING 부터 이어서(같은 transfer_id 로 보냄)
    _wait_http(env.bank_proc, f"{env.bank_url}/")
    assert env.wait_final(tid)["status"] == "COMPLETED"
    assert env.sim_deposits(tid) == 1
    r = env.bank("POST", "/v1/interbank/transfers", key=key, json=body)  # 같은 키로 다시 → 같은 transfer_id
    assert r.json()["data"]["transfer_id"] == tid and r.json()["data"]["status"] == "COMPLETED"
    assert env.sim_deposits(tid) == 1
    assert env.balances()[ACC2] == before[ACC2] - 13_000


def test_same_idempotency_key_twice_is_one_transfer(env):
    before = env.balances()
    key = uuid.uuid4().hex
    body = {"from_account_id": ACC2, "to_bank": "902", "to_account": OK_ACCOUNT, "amount": 14_000,
            "expected_holder_name": "김철수"}
    first = env.bank("POST", "/v1/interbank/transfers", key=key, json=body)
    second = env.bank("POST", "/v1/interbank/transfers", key=key, json=body)
    assert first.json()["data"]["transfer_id"] == second.json()["data"]["transfer_id"]
    tid = first.json()["data"]["transfer_id"]
    assert second.headers.get("Idempotent-Replayed") == "true"
    assert env.sim_deposits(tid) == 1
    assert len(env.bank_sql("SELECT 1 FROM interbank_transfers WHERE idempotency_key = %s", key)) == 1
    assert env.balances()[ACC2] == before[ACC2] - 14_000

    # 에이전트 쪽: 같은 request_id 로 approve 를 두 번 할 수 없고(이미 끝남), 같은 키라 은행도 한 번
    orchestration, _ = env.agent()
    rid = f"idem-{uuid.uuid4().hex[:8]}"
    params = {"from_id": ACC2, "to_bank": "902", "to_account": OK_ACCOUNT, "amount": 1_000, "holder_name": "김철수"}
    orchestration.propose("interbank.transfer", params, "demo-user", "t-idem", rid)
    assert orchestration.approve(rid).success
    assert orchestration.propose("interbank.transfer", params, "demo-user", "t-idem", rid).status.name == "EXECUTED"
    assert len(env.bank_sql("SELECT 1 FROM interbank_transfers WHERE idempotency_key = %s", rid)) == 1


def test_holder_changed_after_approval_moves_no_money(env):
    orchestration, _ = env.agent()
    before = env.balances()
    posts_before = len([c for c in env.proxy.calls if c[1] == "/v1/transfers"])
    rid = f"holder-{uuid.uuid4().hex[:8]}"
    # 승인 카드에는 "이영희"가 보였는데 보내기 직전 조회하니 "김철수"(승인 뒤 바뀐 상황)
    params = {"from_id": ACC2, "to_bank": "902", "to_account": OK_ACCOUNT, "amount": 15_000, "holder_name": "이영희"}
    orchestration.propose("interbank.transfer", params, "demo-user", "t-holder", rid)
    result = orchestration.approve(rid)
    assert result.success is False and result.error_type == "RecipientHolderChangedError"
    assert env.balances() == before
    assert len([c for c in env.proxy.calls if c[1] == "/v1/transfers"]) == posts_before
    r = env.bank("POST", "/v1/interbank/transfers", key=uuid.uuid4().hex,
                 json={**{"from_account_id": ACC2, "to_bank": "902", "to_account": OK_ACCOUNT, "amount": 15_000},
                       "expected_holder_name": "이영희"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "HOLDER_CHANGED"
    assert env.balances() == before


def test_agent_tool_refuses_name_mismatch_before_approval(env):
    from langgraph_mini.agent.propose_tools import build_tools

    orchestration, _ = env.agent()
    tools = {t.name: t for t in build_tools(orchestration, FakeConfirmation(), include_interbank=True)}
    config = {"configurable": {"thread_id": "t-mismatch", "requester_id": "demo-user"}}
    out = tools["transfer_to_other_bank"].invoke(
        {"type": "tool_call", "id": "mm-1", "name": "transfer_to_other_bank",
         "args": {"from_id": ACC2, "to_bank": "902", "to_account": OK_ACCOUNT, "amount": 1000, "holder_name": "이영희"}},
        config=config,
    )
    assert out.content.startswith("실패(RecipientNameMismatchError)") and "김철수" in out.content
    assert orchestration.get_pending("t-mismatch") == []
    out = tools["inquire_recipient"].invoke({"to_bank": "902", "to_account": NO_ACCOUNT}, config=config)
    assert out.startswith("실패(RecipientNotFoundError)")
    out = tools["inquire_recipient"].invoke({"to_bank": env.bank_code, "to_account": "901-0001-01"}, config=config)
    assert out.startswith("실패(InterbankSameBankError)")


# ── 902 → 은행 A(받는 쪽) ───────────────────────────────────────────────


def test_simbank_sends_to_bank_a_and_redelivery_deposits_once(env):
    before = env.balances()
    # (가) 허브 셀프 시험(3.7): 허브가 902 명의로 은행 A 에 입금 → 같은 transfer_id 재전송 → 입금 확인
    r = env.hub_signed("POST", "/v1/test-receive", {"to_account": "901-0003-01", "amount": 1_000})
    assert r.status_code == 200 and r.json()["status"] == "COMPLETED", r.text
    assert r.json()["receiver_reply"]["signature_valid"] is True and r.json()["holder_name"] == "이영희"
    tid = r.json()["transfer_id"]
    r = env.hub_signed("POST", f"/v1/test-receive/{tid}/resend")
    assert r.json()["receiver_reply"]["status"] == 200 and r.json()["receiver_reply"]["body"]["status"] == "COMPLETED"
    r = env.hub_signed("GET", f"/v1/test-receive/{tid}/status")
    assert r.json()["receiver_reply"]["status"] == 200 and r.json()["hub_status"] == "COMPLETED"
    assert env.bank_received(tid) == 1
    r = env.hub_signed("POST", "/v1/test-receive", {"to_account": "999-999-999999", "amount": 1_000})
    assert r.status_code == 404 and r.json()["status"] == "FAILED" and r.json()["receiver_reply"]["signature_valid"]

    # (나) SimBank 고객이 화면 API 로 은행 A 계좌에 보냄(허브 3.3 → 은행 A 4.2)
    r = httpx.post(f"{env.sim_url}/sim/api/transfers", headers={"X-Sim-Password": env.sim_password}, timeout=30,
                   json={"from_account": "110-123-0001", "to_bank": env.bank_code, "to_account": "901-0001-02",
                         "amount": 20_000, "memo": "시험"})
    assert r.status_code == 200 and r.json()["status"] == "COMPLETED", r.text
    assert r.json()["holder_name"] == "데모 사용자"
    sim_tid = r.json()["transfer_id"]
    assert env.bank_received(sim_tid) == 1
    after = env.balances()
    assert after[ACC4] == before[ACC4] + 1_000 and after[ACC2] == before[ACC2] + 20_000


# ── 돈의 합(마지막에) ────────────────────────────────────────────────


def test_zz_money_adds_up_between_bank_a_and_hub(env):
    """은행 A(사용자 계좌 + 중간 계정)와 허브 기록이 맞는다. 처리 중이 다 끝날 때까지 기다린 뒤 본다."""
    wait_until(lambda: not env.bank_sql("SELECT 1 FROM interbank_transfers WHERE status IN ('SENDING','PENDING')"),
               40, 0.5, "처리 중 이체 마무리")
    ledger = env.ledger()
    sent = ledger["sent"]
    completed = sent.get("COMPLETED", {"amount": 0})["amount"]
    assert ledger["suspense"] == 0  # 확정된 것만 남음 → 중간 계정은 비어 있음
    assert ledger["user_total"] + ledger["suspense"] == SEED_TOTAL + ledger["received"]["amount"] - completed

    hub = env.hub_transfers()
    rows = env.bank_sql("SELECT transfer_id, status, amount FROM interbank_transfers")
    for tid, status, amount in rows:
        if status == "COMPLETED":
            assert hub[tid]["status"] == "COMPLETED" and hub[tid]["amount"] == amount, tid
            assert env.sim_deposits(tid) == 1, tid
        else:  # FAILED: 허브도 FAILED(받는 은행 거절)이거나 접수 전 거절로 기록이 없음
            assert tid not in hub or hub[tid]["status"] == "FAILED", tid
    hub_sent_completed = sum(t["amount"] for t in hub.values()
                             if t["from_bank"] == env.bank_code and t["status"] == "COMPLETED")
    hub_received_completed = sum(t["amount"] for t in hub.values()
                                 if t["to_bank"] == env.bank_code and t["status"] == "COMPLETED")
    assert hub_sent_completed == completed
    assert hub_received_completed == ledger["received"]["amount"]
    negative = env.bank_sql("SELECT account_id FROM accounts WHERE balance < 0")
    assert negative == []
