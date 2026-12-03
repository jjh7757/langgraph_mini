"""확인 작업(워커): PENDING · SENDING 다른 은행 이체를 주기적으로 허브 3.4 로 확인해 마무리한다(SPEC 6절 4-1 · 5).

- 앱 lifespan 에서 띄운다(BANK_INTERBANK_WORKER_ENABLED, 허브 설정이 있을 때만). 간격은
  BANK_INTERBANK_WORKER_INTERVAL_SECONDS(기본 30초, 시험 · 시연은 1~3초).
- 시작하자마자 한 바퀴: 지난번에 남은 것부터 이어서(SENDING 은 전부 — 이 프로세스에서 보내는 중인 것이 없다).
- 시험은 /v1/_test/interbank/worker 로 멈추고 켜고, /run-once 로 한 바퀴를 바로 돌린다.
"""

import asyncio
import logging

from bank_server.core.config import get_settings
from bank_server.domains.interbank.service import interbank_service

logger = logging.getLogger(__name__)


class InterbankWorker:
    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._paused = False
        self._lock = asyncio.Lock()  # 한 바퀴씩만(주기 실행과 run-once 가 겹치지 않게)

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done() and not self._paused

    def start(self) -> None:
        self._paused = False
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="interbank-worker")

    def pause(self) -> None:
        self._paused = True

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def run_once(self, *, include_all_sending: bool = False) -> int:
        async with self._lock:
            return await interbank_service.run_once(include_all_sending=include_all_sending)

    async def _loop(self) -> None:
        first = True
        while True:
            if not self._paused:
                try:
                    done = await self.run_once(include_all_sending=first)
                    if done:
                        logger.info("다른 은행 이체 %d건 확인", done)
                except Exception:  # 태스크가 죽으면 확인이 영영 멈추므로 기록만 하고 계속 돈다
                    logger.exception("다른 은행 이체 확인 작업 오류")
                first = False
            await asyncio.sleep(get_settings().interbank_worker_interval_seconds)


interbank_worker = InterbankWorker()
