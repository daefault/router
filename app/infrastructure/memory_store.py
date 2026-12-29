"""Хранилище операций в памяти процесса. Только для тестов: сервис работает на Redis.

Поведение совпадает с RedisOperationStore, это проверяет общий набор
tests/test_operation_store.py.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import count

from app.core.config import RouterSettings
from app.domain.models import RouterJob, TerminalResult, utc_now
from app.domain.operation import JobLease, OperationRecord, OperationView, classify


@dataclass
class _Entry:
    request_id: str
    consumer: str | None = None
    held_until: datetime | None = None


class InMemoryOperationStore:
    def __init__(
        self, settings: RouterSettings, *, clock: Callable[[], datetime] = utc_now
    ) -> None:
        self._clock = clock
        self._max_waiting = settings.max_pending_jobs
        self._lease = timedelta(seconds=settings.worker_lease_seconds)
        self._replay_ttl = timedelta(seconds=settings.dedup_tombstone_ttl_seconds)
        self._result_ttl = timedelta(seconds=settings.result_ttl_seconds)
        self._ids = count(1)
        self._records: dict[str, OperationRecord] = {}
        self._entries: dict[str, _Entry] = {}
        self._snapshots: dict[str, RouterJob] = {}
        self._answers: dict[tuple[str, int], TerminalResult] = {}
        self.ready = True

    async def is_ready(self) -> bool:
        return self.ready

    async def waiting_count(self) -> int:
        return sum(entry.consumer is None for entry in self._entries.values())

    async def lookup(
        self, *, request_id: str, actor_id: str, fingerprint: str | None = None
    ) -> OperationView:
        record = self._records.get(request_id)
        status = classify(
            record,
            actor_id=actor_id,
            fingerprint=fingerprint,
            now=self._clock(),
            replay_ttl=self._replay_ttl,
            result_ttl=self._result_ttl,
        )
        if record is None or status in ("miss", "not_found", "conflict"):
            return OperationView(status)
        result = record.result if status == "terminal" else None
        if result is not None and result.status == "done":
            result = self._answers.get((request_id, record.generation))
            if result is None:
                return OperationView("expired", record.chat_id)
        return OperationView(status, record.chat_id, result)

    async def submit(self, job: RouterJob, fingerprint: str) -> OperationView:
        existing = await self.lookup(
            request_id=job.request_id, actor_id=job.actor_id, fingerprint=fingerprint
        )
        if existing.status != "miss":
            return existing
        if await self.waiting_count() >= self._max_waiting:
            return OperationView("queue_full")
        self._records[job.request_id] = OperationRecord(
            request_id=job.request_id,
            chat_id=job.chat_id,
            actor_id=job.actor_id,
            fingerprint=fingerprint,
            created_at=self._clock(),
        )
        self._snapshots[job.request_id] = job
        self._entries[str(next(self._ids))] = _Entry(job.request_id)
        return OperationView("created", job.chat_id)

    async def next_lease(self, consumer: str, *, wait_seconds: float = 0.0) -> JobLease | None:
        now = self._clock()
        for entry_id, entry in self._entries.items():
            if entry.held_until is not None and entry.held_until > now:
                continue
            record = self._records[entry.request_id]
            entry.consumer, entry.held_until = consumer, now + self._lease
            state = record.state
            self._records[entry.request_id] = replace(
                record,
                generation=record.generation + 1,
                state="running" if state == "queued" else state,
            )
            saved = None
            if state == "dispatching" and record.dispatch_generation is not None:
                saved = self._answers.get((entry.request_id, record.dispatch_generation))
            return JobLease(
                request_id=entry.request_id,
                chat_id=record.chat_id,
                entry_id=entry_id,
                consumer=consumer,
                generation=record.generation + 1,
                state=state,
                created_at=record.created_at,
                job=self._snapshots.get(entry.request_id),
                saved_result=saved,
            )
        await asyncio.sleep(min(wait_seconds, 0.01))
        return None

    async def renew(self, lease: JobLease) -> bool:
        entry = self._entries.get(lease.entry_id)
        if entry is None or self._records[lease.request_id].generation != lease.generation:
            return False
        entry.held_until = self._clock() + self._lease
        return True

    async def mark_dispatching(self, lease: JobLease) -> bool:
        record = self._records[lease.request_id]
        if record.generation != lease.generation or record.state != "running":
            return False
        self._records[lease.request_id] = replace(
            record, state="dispatching", dispatch_generation=lease.generation
        )
        return True

    async def finish(self, lease: JobLease, result: TerminalResult) -> bool:
        record = self._records[lease.request_id]
        if record.generation != lease.generation or record.state == "terminal":
            return False
        if result.status == "done":
            self._answers[(lease.request_id, lease.generation)] = result
        self._records[lease.request_id] = replace(
            record, state="terminal", finished_at=self._clock(), result=result
        )
        self._snapshots.pop(lease.request_id, None)
        self._entries.pop(lease.entry_id, None)
        return True

    async def aclose(self) -> None:
        return None

    # Потеря данных временного Redis: для тестов восстановления.

    def drop_answer(self, request_id: str) -> None:
        for key in [key for key in self._answers if key[0] == request_id]:
            del self._answers[key]

    def drop_snapshot(self, request_id: str) -> None:
        self._snapshots.pop(request_id, None)
