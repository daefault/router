from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from app.domain.models import DlpCheckResult, DlpFragment, RouterJob, TerminalResult
from app.domain.operation import JobLease, OperationView


class StoreUnavailableError(Exception):
    """Временный или постоянный Redis не ответил."""


class LeaseLostError(Exception):
    """Задачу забрал другой обработчик: писать и вызывать модель больше нельзя."""


class DlpClientPort(Protocol):
    async def is_ready(self) -> bool: ...
    async def check_batch(
        self, request_id: str, fragments: Sequence[DlpFragment], timeout_seconds: float
    ) -> DlpCheckResult: ...
    async def aclose(self) -> None: ...


class OperationStorePort(Protocol):
    """Состояния операций, очередь, снимки запросов и готовые ответы."""

    async def is_ready(self) -> bool: ...
    async def waiting_count(self) -> int: ...

    async def lookup(
        self, *, request_id: str, actor_id: str, fingerprint: str | None = None
    ) -> OperationView: ...
    async def submit(self, job: RouterJob, fingerprint: str) -> OperationView: ...

    async def next_lease(self, consumer: str, *, wait_seconds: float = 0.0) -> JobLease | None: ...
    async def renew(self, lease: JobLease) -> bool: ...
    async def mark_dispatching(self, lease: JobLease) -> bool: ...
    async def finish(self, lease: JobLease, result: TerminalResult) -> bool: ...

    async def aclose(self) -> None: ...
