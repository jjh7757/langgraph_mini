import importlib.util

if importlib.util.find_spec("asyncpg") is None or importlib.util.find_spec("bank_server") is None:
    # langgraph_mini 루트에서 `uv run pytest` 를 돌리면 bank 의존성이 없는 환경이다.
    # 이 폴더는 독립 uv 프로젝트(bank/)라 그때는 모으지 않는다 — 루트 시험 결과는 예전 그대로.
    collect_ignore_glob = ["*.py"]
else:
    from tests.support import *  # noqa: F403  픽스처 등록(_database, client, factory, anyio_backend)
    from tests.support import _database  # noqa: F401  밑줄 이름은 * 로 안 들어옴
