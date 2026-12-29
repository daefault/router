"""Обработчик очереди: берёт задачу в аренду, ведёт её до итога и подтверждает."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
import logging
import time

from app.application.ports import LeaseLostError, OperationStorePort, StoreUnavailableError
from app.application.processor import RequestProcessor, failed_result
from app.core.config import RouterSettings
from app.core.errors import ErrorCode
from app.core.safe_logging import get_safe_logger, log_safe_event
from app.domain.models import TerminalResult, utc_now
from app.domain.operation import JobLease

_WAIT_SECONDS = 1.0


class RequestWorker:
    def __init__(
        self,
        *,
        store: OperationStorePort,
        processor: RequestProcessor,
        settings: RouterSettings,
        consumer: str = "worker",
        clock: Callable[[], datetime] = utc_now,
        logger: logging.Logger | None = None,
    ) -> None:
        self._store = store
        self._processor = processor
        self._queue_wait = timedelta(seconds=settings.queue_wait_timeout_seconds)
        self._operation_limit = timedelta(seconds=settings.operation_deadline_seconds)
        self._renew_interval = settings.worker_lease_seconds / 3
        self._consumer = consumer
        self._clock = clock
        self._logger = logger or get_safe_logger("router.worker")

    async def run(self, stop: asyncio.Event) -> None:
        """Работает до сигнала остановки. Ошибка одной задачи не останавливает остальные."""
        while not stop.is_set():
            try:
                await self.process_next(wait_seconds=_WAIT_SECONDS)
                continue
            except StoreUnavailableError as exc:
                log_safe_event(self._logger, "store_unavailable", code=str(exc))
            except Exception as exc:
                log_safe_event(self._logger, "worker_error", code=type(exc).__name__)
            await _pause(stop, _WAIT_SECONDS)

    async def process_next(self, *, wait_seconds: float = 0.0) -> TerminalResult | None:
        lease = await self._store.next_lease(self._consumer, wait_seconds=wait_seconds)
        return None if lease is None else await self._handle(lease)

    async def drain(self) -> list[TerminalResult]:
        results: list[TerminalResult] = []
        while (result := await self.process_next()) is not None:
            results.append(result)
        return results

    async def _handle(self, lease: JobLease) -> TerminalResult | None:
        started = time.monotonic()
        renewal = asyncio.create_task(self._keep_lease(lease))
        try:
            result = await self._resolve(lease)
            saved = await self._store.finish(lease, result)
        except LeaseLostError:
            saved = False
        finally:
            renewal.cancel()
            await asyncio.gather(renewal, return_exceptions=True)
        if not saved:
            log_safe_event(self._logger, "lease_lost", request_id=lease.request_id)
            return None
        log_safe_event(
            self._logger,
            "request_finished",
            request_id=result.request_id,
            status=result.status,
            code=result.error_code or result.reason_code or "OK",
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        return result

    async def _resolve(self, lease: JobLease) -> TerminalResult:
        if lease.state == "dispatching":
            # Прошлый обработчик уже начал вызов модели, второй раз вызывать её нельзя.
            return lease.saved_result or failed_result(lease, ErrorCode.UNKNOWN_OUTCOME)

        age = self._clock() - lease.created_at
        waited_too_long = lease.state == "queued" and age > self._queue_wait
        if waited_too_long or age > self._operation_limit:
            return failed_result(lease, ErrorCode.TIMEOUT)
        if lease.job is None:
            return failed_result(lease, ErrorCode.INTERNAL_ERROR)

        async def mark_dispatching() -> None:
            if not await self._store.mark_dispatching(lease):
                raise LeaseLostError(lease.request_id)

        try:
            return await self._processor.process(
                lease.job,
                deadline=lease.created_at + self._operation_limit,
                mark_dispatching=mark_dispatching,
            )
        except (LeaseLostError, StoreUnavailableError):
            raise  # итог запишет тот, кто заберёт задачу
        except Exception as exc:
            log_safe_event(
                self._logger,
                "request_error",
                request_id=lease.request_id,
                code=type(exc).__name__,
            )
            return failed_result(lease, ErrorCode.INTERNAL_ERROR)

    async def _keep_lease(self, lease: JobLease) -> None:
        while True:
            await asyncio.sleep(self._renew_interval)
            try:
                if not await self._store.renew(lease):
                    return
            except StoreUnavailableError:
                continue


async def _pause(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except TimeoutError:
        pass
