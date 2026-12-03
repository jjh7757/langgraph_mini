# 은행 A(901) 이미지 — docker-compose.yml(로컬 전용)이 쓴다. 마이그레이션 · 시드 · uvicorn 은 compose 의 command 로.
# 설정은 모두 환경 변수(BANK_*) — bank/.env 는 이미지에 넣지 않는다(.dockerignore).
FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1 PYTHONIOENCODING=utf-8
WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
COPY alembic ./alembic
COPY alembic.ini ./
RUN uv sync --frozen --no-dev

ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 8001
CMD ["sh", "-c", "alembic upgrade head && python -m bank_server.seed && exec uvicorn bank_server.main:app --host 0.0.0.0 --port 8001"]
