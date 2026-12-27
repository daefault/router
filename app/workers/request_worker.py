from __future__ import annotations

from app.application.ports import JobQueuePort
from app.application.processor import RequestProcessor
from app.domain.models import RouterJob, TerminalResult


class RequestWorker:
    def __init__(self, *, queue: JobQueuePort, processor: RequestProcessor) -> None:
        self._queue = queue
        self._processor = processor

    async def process_next(self) -> TerminalResult | None:
        job = self._queue.dequeue()
        if job is None:
            return None
        return await self._processor.process(job)

    async def drain(self) -> list[TerminalResult]:
        results: list[TerminalResult] = []
        while (res := await self.process_next()) is not None:
            results.append(res)
        return results

    async def execute_direct(self, job: RouterJob) -> TerminalResult:
        return await self._processor.process(job)
