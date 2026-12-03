"""SQL/Redis 레포지토리 테스트 공용 픽스처.

TEST_DATABASE_URL/TEST_REDIS_URL 환경변수가 없으면 해당 픽스처를 쓰는 테스트는 건너뜀
(로컬에서 `docker compose -f docker-compose.dev.yml up -d` 후 그 값을 넣어야 실행됨).
"""

import os
import sys
from pathlib import Path

import pytest

# 평가 하네스(evals/)를 은행 백엔드 시험에서도 쓰려고 프로젝트 루트를 import 경로에 둔다
# (`python -m pytest` 로 돌릴 때와 같은 상태 — `uv run pytest` 는 루트를 넣지 않는다).
_PROJECT_ROOT = str(Path(__file__).resolve().parents[1])
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL")

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "src" / "langgraph_mini" / "db" / "schema.sql"

# 외래키 의존 순서를 신경 쓸 필요 없이 한 번에 비우기 위해 CASCADE 사용
_TABLES = ["reissue_requests", "cards", "transactions", "accounts", "bills", "completed_requests"]


@pytest.fixture
def pg_conn():
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set — docker-compose.dev.yml로 로컬 Postgres를 띄워야 함")

    import psycopg

    from langgraph_mini.db.postgres import bind_connection

    connection = psycopg.connect(TEST_DATABASE_URL, autocommit=True)
    connection.execute(SCHEMA_PATH.read_text(encoding="utf-8"))
    for table in _TABLES:
        connection.execute(f"TRUNCATE TABLE {table} CASCADE")
    connection.autocommit = False

    with connection.transaction(), bind_connection(connection):
        yield connection

    connection.close()


@pytest.fixture
def redis_client():
    if not TEST_REDIS_URL:
        pytest.skip("TEST_REDIS_URL not set — docker-compose.dev.yml로 로컬 Redis를 띄워야 함")

    import redis

    client = redis.Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    client.flushdb()
    yield client
    client.flushdb()


@pytest.fixture
def api_client(monkeypatch):
    """api/app.py를 실제 TEST_DATABASE_URL/TEST_REDIS_URL로 통째로 띄운 TestClient.
    lifespan이 그대로 실행되므로(ensure_demo_data 포함) 매 테스트가 깨끗한 데모 데이터
    (demo-acc-1/2, demo-card-1, demo-bill-1)로 시작한다. GOOGLE_API_KEY는 빈 문자열로
    막아서(.env에 실제 키가 있어도 load_dotenv가 덮어쓰지 않음) 챗봇 그래프는 안 뜨게 한다
    — REST 엔드포인트 테스트엔 필요 없다."""
    if not TEST_DATABASE_URL or not TEST_REDIS_URL:
        pytest.skip(
            "TEST_DATABASE_URL/TEST_REDIS_URL not set — docker-compose.dev.yml로 로컬 "
            "Postgres/Redis를 띄워야 함"
        )

    import psycopg
    import redis

    connection = psycopg.connect(TEST_DATABASE_URL, autocommit=True)
    connection.execute(SCHEMA_PATH.read_text(encoding="utf-8"))
    for table in _TABLES:
        connection.execute(f"TRUNCATE TABLE {table} CASCADE")
    connection.close()
    redis.Redis.from_url(TEST_REDIS_URL, decode_responses=True).flushdb()

    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    monkeypatch.setenv("REDIS_URL", TEST_REDIS_URL)
    monkeypatch.setenv("GOOGLE_API_KEY", "")
    monkeypatch.setenv("GEMINI_API_KEY", "")

    from fastapi.testclient import TestClient

    from langgraph_mini.api.app import app

    with TestClient(app) as client:
        yield client


# ── 은행 서버(bank/) 를 하위 프로세스로 띄우는 픽스처 ─────────────────────────
#
# BANK_TEST_SERVER 가 없으면 이 픽스처를 쓰는 시험(tests/test_bank_backend.py 등)은 건너뛴다 — 기존 CI 그대로.
#   BANK_TEST_SERVER=1          bank/ 의 uvicorn 을 빈 포트로 띄운다(DB 는 BANK_TEST_DATABASE_URL,
#                               기본 postgresql+asyncpg://postgres@127.0.0.1:55432/bank_agent_test — 없으면 만들고
#                               스키마를 비운 뒤 alembic upgrade head, 시험 전용 엔드포인트 켬). 끝나면 끈다.
#   BANK_TEST_SERVER=http://…   이미 떠 있는 은행(BANK_ENABLE_TEST_ENDPOINTS=1)을 그대로 쓴다.

BANK_TEST_SERVER = os.environ.get("BANK_TEST_SERVER")
BANK_TEST_DATABASE_URL = os.environ.get(
    "BANK_TEST_DATABASE_URL", "postgresql+asyncpg://postgres@127.0.0.1:55432/bank_agent_test"
)
BANK_DIR = Path(__file__).resolve().parents[1] / "bank"


def _prepare_bank_database(url: str) -> None:
    import psycopg

    dsn = url.replace("postgresql+asyncpg://", "postgresql://", 1)
    db_name = dsn.rsplit("/", 1)[1].split("?", 1)[0]
    admin_dsn = dsn.rsplit("/", 1)[0] + "/postgres"
    with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=5) as admin:
        if admin.execute("SELECT 1 FROM pg_database WHERE datname = %s", (db_name,)).fetchone() is None:
            admin.execute(f'CREATE DATABASE "{db_name}"')
    with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")


def _bank_python() -> Path:
    import shutil
    import subprocess

    subprocess.run([shutil.which("uv") or "uv", "sync", "--quiet"], cwd=BANK_DIR, check=True)
    for candidate in (BANK_DIR / ".venv" / "Scripts" / "python.exe", BANK_DIR / ".venv" / "bin" / "python"):
        if candidate.exists():
            return candidate
    raise RuntimeError("bank/.venv 의 python 을 찾지 못함")


@pytest.fixture(scope="session")
def bank_server_url(tmp_path_factory):
    if not BANK_TEST_SERVER:
        pytest.skip("BANK_TEST_SERVER not set — 은행 서버(bank/)로 도는 결정적 시험은 건너뜀")
    if BANK_TEST_SERVER.startswith("http"):
        yield BANK_TEST_SERVER.rstrip("/")
        return

    import secrets
    import socket
    import subprocess
    import time

    import httpx

    _prepare_bank_database(BANK_TEST_DATABASE_URL)
    python = _bank_python()
    env = {
        **os.environ,
        "BANK_DATABASE_URL": BANK_TEST_DATABASE_URL,
        "BANK_JWT_SECRET_KEY": secrets.token_hex(32),
        "BANK_ENABLE_TEST_ENDPOINTS": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    env.pop("VIRTUAL_ENV", None)
    subprocess.run([str(python), "-m", "alembic", "upgrade", "head"], cwd=BANK_DIR, env=env, check=True)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"
    log_path = tmp_path_factory.mktemp("bank_server") / "uvicorn.log"
    log = open(log_path, "wb")
    # cwd 는 임시 폴더 — bank/.env(사용자 시연 설정)를 읽지 않게. 설정은 위 환경 변수뿐이다.
    process = subprocess.Popen(
        [str(python), "-m", "uvicorn", "bank_server.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=log_path.parent,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 60
        while True:
            if process.poll() is not None:
                raise RuntimeError(f"은행 서버가 바로 꺼짐: {log_path.read_text(encoding='utf-8', errors='replace')}")
            try:
                if httpx.get(base_url + "/", timeout=1.0).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline:
                raise RuntimeError("은행 서버가 60초 안에 뜨지 않음")
            time.sleep(0.2)
        yield base_url
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
        log.close()
