"""로컬 허브 devserver(허브 + SimBank 902) + 은행 A uvicorn 을 빈 포트로 띄우는 도우미 — 시험 · 평가 공용.

3단계 허브 시험(tests/test_bank_hub.py)의 픽스처를 옮긴 것. 그 시험, 4단계 장애 주입 실험(evals/faults/),
golden set 평가(`evals.run_eval --backend bank --hub-stack`)가 같은 것을 쓴다. 운영 허브에는 붙지 않는다.

`start_hub_stack(work, ...)`(컨텍스트 매니저)가 하는 일:
  1) clearing-hub 의 devserver 를 빈 포트 · 임시 폴더(work — SQLite 허브 DB, .env.dev 가 여기 생김)로 띄운다.
     허브 재확인 간격 · 받는 은행 타임아웃 · SimBank 지연은 hub_env 로(RETRY_INTERVAL_SECONDS ·
     RECEIVER_TIMEOUT_SECONDS · SIM_DELAY_SECONDS), 셀프 등록 코드는 901 부터, SimBank 장부는 파일(SIM_DB_PATH).
  2) 은행 A DB(bank_db_url)를 만들고(없으면) 스키마를 비운 뒤 alembic upgrade.
  3) 관리자 토큰(.env.dev)으로 초대 코드를 받아 `bank_server.hub_register` 로 셀프 등록하고 예치금을 넣는다.
  4) 은행 A uvicorn 을 띄운다(cwd = work — bank/.env 를 읽지 않는다. 설정은 모두 환경 변수). 은행 → 허브 호출은 이
     프로세스 안의 "장애 주입 프록시"(FaultProxy)를 거친다.
  5) 끝나면 모든 프로세스 · 프록시를 끈다.
"""

import base64
import json
import os
import secrets
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
BANK_DIR = ROOT / "bank"
HUB_DIR = Path(os.environ.get("CLEARING_HUB_DIR", str(ROOT.parent / "clearing-hub")))
HOST = "127.0.0.1"
SEED_PASSWORD = "demo-pass-1234"  # bank_server/seed.py 의 시험용 비밀번호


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


def venv_python(project: Path) -> Path:
    subprocess.run([shutil.which("uv") or "uv", "sync", "--quiet"], cwd=project, check=True)
    for candidate in (project / ".venv" / "Scripts" / "python.exe", project / ".venv" / "bin" / "python"):
        if candidate.exists():
            return candidate
    raise RuntimeError(f"{project}/.venv 의 python 을 찾지 못함")


def clean_env(**extra: str) -> dict[str, str]:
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


def wait_http(proc: Proc, url: str, timeout: float = 60.0) -> None:
    def ok():
        if not proc.alive():
            raise RuntimeError(f"{proc.name} 가 바로 꺼짐:\n{proc.log()[-3000:]}")
        try:
            return httpx.get(url, timeout=1.0).status_code == 200
        except httpx.HTTPError:
            return False

    wait_until(ok, timeout, 0.2, f"{proc.name} 시작")


class FaultProxy:
    """은행 A → 허브 사이의 장애 주입 프록시(이 프로세스 안, uvicorn 스레드).

    - fail(method, path, mode, times): 그 요청에 장애를 준다. mode "before" = 허브에 보내지 않고 503,
      "after" = 허브에 보내 처리시킨 뒤 응답을 버리고 503(응답 유실 — 은행은 결과를 모른다).
    - inquiry_override[to_account] = 이름: 수취 조회를 허브 대신 답한다(허브 개인키로 응답 서명 — 시험 환경의 키).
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
            r = httpx.post(f"{self.bank_url}/v1/users/login", json={"login_id": user, "password": SEED_PASSWORD})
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

    # ── 은행 A 프로세스를 하나 더(같은 DB) — 장애 주입(출금 직후 죽는 인스턴스 등) ──
    def extra_bank(self, name: str, port: int, **extra_env: str) -> Proc:
        proc = Proc(name, [*self.bank_launcher, "--host", HOST, "--port", str(port)], self.work,
                    {**self.bank_env, **extra_env}, self.work)
        self._procs.append(proc)
        return proc

    # ── 에이전트(은행 백엔드 Orchestration) ──
    def agent(self, *, trace_repo=None, pending_repo=None, completed_repo=None):
        """trace_repo · pending_repo · completed_repo: 운영자 추적 · 재시작 시험(5단계)에서 저장소를 넘길 때. 생략하면 메모리."""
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
            pending_repo=pending_repo or MemoryPendingRepository(),
            completed_repo=completed_repo or MemoryCompletedRequestRepository(),
            followup_repo=repo,
            trace_repo=trace_repo,
        )
        return orchestration, FollowupService(orchestration, repo)


def prepare_bank_database(bank_db_url: str) -> str:
    """DB 가 없으면 만들고 public 스키마를 비운다. psycopg DSN 을 돌려준다."""
    import psycopg

    dsn = bank_db_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    db_name = dsn.rsplit("/", 1)[1]
    with psycopg.connect(dsn.rsplit("/", 1)[0] + "/postgres", autocommit=True, connect_timeout=5) as admin:
        if admin.execute("SELECT 1 FROM pg_database WHERE datname = %s", (db_name,)).fetchone() is None:
            admin.execute(f'CREATE DATABASE "{db_name}"')
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
    return dsn


DEFAULT_HUB_ENV = {"RETRY_INTERVAL_SECONDS": "1", "RECEIVER_TIMEOUT_SECONDS": "1", "SIM_DELAY_SECONDS": "3"}
DEFAULT_BANK_ENV = {"BANK_INTERBANK_WORKER_INTERVAL_SECONDS": "1", "BANK_INTERBANK_SENDING_GRACE_SECONDS": "1",
                    "BANK_HUB_TIMEOUT_SECONDS": "8"}


@contextmanager
def start_hub_stack(
    work: Path,
    bank_db_url: str,
    *,
    hub_env: dict[str, str] | None = None,
    bank_env: dict[str, str] | None = None,
    bank_launcher: list[str] | None = None,
    deposit: int = 100_000_000,
    bank_port: int | None = None,
    proxy: bool = True,
):
    """허브 + SimBank + 은행 A 를 띄우고 HubEnv 를 돌려준다. 빠져나가면 모두 끈다.

    hub_env · bank_env: 기본값(DEFAULT_*)에 덮어쓸 환경 변수. bank_launcher: 은행 A 를 띄울 명령의 앞부분
    (기본 `<bank python> -m uvicorn bank_server.main:app`, 뒤에 --host --port 가 붙는다 — 장애 실험의 "설계를 뺀 판"이
    부품을 바꿔 끼운 은행을 띄울 때 쓴다). proxy=False 면 장애 주입 프록시 없이 은행 → 허브 직접(프록시는 이 프로세스
    안의 스레드라, 에이전트 스레드가 많은 실험에서는 GIL 을 나눠 써 느려진다 — 프록시 장애를 쓰지 않는 장애 실험용)."""
    import psycopg  # noqa: F401  (DB 준비에 필요 — 없으면 여기서 바로 알게)

    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    hub_port, sim_port, proxy_port = free_port(), free_port(), free_port()
    bank_port = bank_port or free_port()
    hub_url, bank_url = f"http://{HOST}:{hub_port}", f"http://{HOST}:{bank_port}"
    sim_db, sim_password = work / "simbank.db", secrets.token_urlsafe(12)
    procs: list[Proc] = []
    proxy_server = proxy_thread = None
    try:
        # 1) 로컬 허브 + SimBank(902). .env.dev · dev_hub.db 는 work 에 생긴다
        hub_python = venv_python(HUB_DIR)
        devserver = Proc(
            "devserver",
            [str(hub_python), "-m", "clearing_hub.devserver", "--hub-port", str(hub_port), "--sim-port", str(sim_port)],
            work,
            clean_env(**{**DEFAULT_HUB_ENV, **(hub_env or {})}, BANK_CODE_START="901", SIM_DB_PATH=str(sim_db),
                      SIM_UI_PASSWORD=sim_password),
            work,
        )
        procs.append(devserver)
        devserver.start()
        wait_http(devserver, f"{hub_url}/v1/hub-key")
        wait_http(devserver, f"http://{HOST}:{sim_port}/health")
        dev_env = dict(line.split("=", 1) for line in (work / ".env.dev").read_text(encoding="utf-8").splitlines()
                       if "=" in line and not line.startswith("#"))
        admin_token, hub_private_key = dev_env["ADMIN_TOKEN"], dev_env["HUB_SIGNING_KEY"]
        hub_key = httpx.get(f"{hub_url}/v1/hub-key").json()

        # 2) 은행 A DB 비우고 마이그레이션
        dsn = prepare_bank_database(bank_db_url)
        bank_python = venv_python(BANK_DIR)
        jwt_secret = secrets.token_hex(32)
        base_env = clean_env(BANK_DATABASE_URL=bank_db_url, BANK_JWT_SECRET_KEY=jwt_secret)
        # alembic 은 bank/ 에서 돌아야 한다(alembic.ini). 설정은 환경 변수가 bank/.env 보다 먼저다.
        subprocess.run([str(bank_python), "-m", "alembic", "upgrade", "head"], cwd=BANK_DIR, env=base_env, check=True,
                       capture_output=True)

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
        if deposit:
            httpx.post(f"{hub_url}/admin/reserve/{bank_code}/deposit", headers={"X-Admin-Token": admin_token},
                       json={"amount": deposit, "memo": "시험 예치금"}).raise_for_status()

        # 4) 장애 주입 프록시 + 은행 A
        import uvicorn

        fault_proxy = None
        if proxy:
            fault_proxy = FaultProxy(hub_url, hub_private_key)
            proxy_server = uvicorn.Server(uvicorn.Config(fault_proxy.app, host=HOST, port=proxy_port,
                                                         log_level="warning", interface="asgi3", lifespan="off"))
            proxy_thread = threading.Thread(target=proxy_server.run, daemon=True)
            proxy_thread.start()
            wait_until(lambda: proxy_server.started, 10, 0.1, "프록시 시작")
        bank_hub_url = f"http://{HOST}:{proxy_port}" if proxy else hub_url

        launcher = bank_launcher or [str(bank_python), "-m", "uvicorn", "bank_server.main:app"]
        full_bank_env = {**base_env, **reg_env, "BANK_HUB_URL": bank_hub_url,
                         "BANK_ENABLE_TEST_ENDPOINTS": "1", **DEFAULT_BANK_ENV, **(bank_env or {})}
        bank = Proc("bank", [*launcher, "--host", HOST, "--port", str(bank_port)], work, full_bank_env, work)
        procs.append(bank)
        bank.start()
        wait_http(bank, f"{bank_url}/")
        httpx.post(f"{bank_url}/v1/_test/reset", json={"scenario": "S0"}).raise_for_status()
        ping = httpx.post(f"{hub_url}/admin/banks/{bank_code}/ping", headers={"X-Admin-Token": admin_token}).json()
        if ping.get("ok") is not True:  # 허브 → 은행 A: 서명 검증 · 응답 서명 정상이어야 한다
            raise RuntimeError(f"허브 → 은행 A ping 실패: {ping}")

        yield HubEnv(
            hub_url=hub_url, sim_url=f"http://{HOST}:{sim_port}", bank_url=bank_url, bank_proc=bank,
            bank_code=bank_code, api_key=reg_env["BANK_HUB_API_KEY"], signing_key=reg_env["BANK_SIGNING_KEY"],
            hub_public_key=hub_key["public_key"] if "public_key" in hub_key else reg_env.get("BANK_HUB_PUBLIC_KEY"),
            admin_token=admin_token, proxy=fault_proxy, sim_db=str(sim_db), sim_password=sim_password,
            bank_dsn=dsn, registered=registered, reg_env=reg_env, bank_env=full_bank_env, bank_python=bank_python,
            bank_launcher=launcher, work=work, proxy_url=bank_hub_url, _procs=procs, _tokens={},
        )
    finally:
        for proc in reversed(procs):
            proc.stop()
        if proxy_server is not None:
            proxy_server.should_exit = True
            proxy_thread.join(timeout=15)  # serve() 가 소켓을 닫고 끝날 때까지
