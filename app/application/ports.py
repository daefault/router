from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from app.domain.models import DlpCheckResult, DlpFragment, RouterJob, TerminalResult


class DlpClientPort(Protocol):
    async def is_ready(self) -> bool: ...
    async def check_batch(
        self, request_id: str, fragments: Sequence[DlpFragment], timeout_seconds: float
    ) -> DlpCheckResult: ...


class JobStorePort(Protocol):
    def get_terminal(self, request_id: str) -> TerminalResult | None: ...
    def save_terminal(self, request_id: str, result: TerminalResult) -> None: ...


class JobQueuePort(Protocol):
    def enqueue(self, job: RouterJob) -> None: ...
    def dequeue(self) -> RouterJob | None: ...
    def pending_count(self) -> int: ...
