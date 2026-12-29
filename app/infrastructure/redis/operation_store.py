"""Хранилище операций на двух Redis. Порядок записи взят из базы, раздел «Очередь и хранение»."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.application.ports import StoreUnavailableError
from app.core.config import RouterSettings
from app.domain.models import RouterJob, TerminalResult, utc_now
from app.domain.operation import JobLease, OperationRecord, OperationView, classify
from app.infrastructure.redis.durable import DurableStore
from app.infrastructure.redis.ephemeral import EphemeralStore


@contextmanager
def _redis_errors() -> Iterator[None]:
    try:
        yield
    except (RedisError, OSError) as exc:
        raise StoreUnavailableError(type(exc).__name__) from exc


class RedisOperationStore:
    def __init__(
        self,
        *,
        ephemeral: Redis,
        durable: Redis,
        settings: RouterSettings,
        clock: Callable[[], datetime] = utc_now,
        namespace: str = "router",
    ) -> None:
        self._clock = clock
        self._replay_ttl = timedelta(seconds=settings.dedup_tombstone_ttl_seconds)
        self._result_ttl = timedelta(seconds=settings.result_ttl_seconds)
        self._ephemeral = EphemeralStore(
            ephemeral,
            namespace=namespace,
            request_ttl_seconds=settings.request_ttl_seconds,
            result_ttl_seconds=settings.result_ttl_seconds,
        )
        self._durable = DurableStore(
            durable,
            namespace=namespace,
            max_waiting=settings.max_pending_jobs,
            replay_ttl_seconds=settings.dedup_tombstone_ttl_seconds,
            lease_seconds=settings.worker_lease_seconds,
        )

    @classmethod
    def from_settings(cls, settings: RouterSettings) -> RedisOperationStore:
        def connect(url: str) -> Redis:
            # Клиент подключается при первом запросе. Срок ответа больше ожидания в XREADGROUP.
            return Redis.from_url(
                url, decode_responses=True, socket_connect_timeout=2, socket_timeout=5
            )

        return cls(
            ephemeral=connect(settings.redis_ephemeral_url),
            durable=connect(settings.redis_durable_url),
            settings=settings,
        )

    async def is_ready(self) -> bool:
        try:
            with _redis_errors():
                await self._ephemeral.ping()
                await self._durable.ping()
        except StoreUnavailableError:
            return False
        return True

    async def waiting_count(self) -> int:
        with _redis_errors():
            return await self._durable.waiting_count()

    async def lookup(
        self, *, request_id: str, actor_id: str, fingerprint: str | None = None
    ) -> OperationView:
        with _redis_errors():
            record = await self._durable.get(request_id)
            return await self._view(record, actor_id, fingerprint)

    async def _view(
        self, record: OperationRecord | None, actor_id: str, fingerprint: str | None
    ) -> OperationView:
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
            result = await self._ephemeral.load_answer(record.answer_ref)
            if result is None:  # временный Redis потерял ответ: исход известен, текста уже нет
                return OperationView("expired", record.chat_id)
        return OperationView(status, record.chat_id, result)

    async def submit(self, job: RouterJob, fingerprint: str) -> OperationView:
        with _redis_errors():
            now = self._clock()
            snapshot_ref = await self._ephemeral.save_snapshot(job)
            # Если связь оборвётся на следующем шаге, задача могла встать в очередь.
            # Поэтому при ошибке снимок не трогаем: он нужен воркеру, а лишний удалит срок.
            status, existing = await self._durable.create(
                OperationRecord(
                    request_id=job.request_id,
                    chat_id=job.chat_id,
                    actor_id=job.actor_id,
                    fingerprint=fingerprint,
                    created_at=now,
                    snapshot_ref=snapshot_ref,
                ),
                now,
            )
            if status == "created":
                return OperationView("created", job.chat_id)
            await self._ephemeral.drop(snapshot_ref)
            if status == "full":
                return OperationView("queue_full")
            return await self._view(existing, job.actor_id, fingerprint)

    async def next_lease(self, consumer: str, *, wait_seconds: float = 0.0) -> JobLease | None:
        with _redis_errors():
            while (entry := await self._durable.take(consumer, wait_seconds)) is not None:
                entry_id, request_id = entry
                claimed = await self._durable.claim(consumer, entry_id, request_id)
                if claimed is None:
                    continue
                state, record = claimed
                saved: TerminalResult | None = None
                if state == "dispatching" and record.dispatch_generation is not None:
                    saved = await self._ephemeral.load_answer(
                        self._ephemeral.answer_ref(request_id, record.dispatch_generation)
                    )
                return JobLease(
                    request_id=request_id,
                    chat_id=record.chat_id,
                    entry_id=entry_id,
                    consumer=consumer,
                    generation=record.generation,
                    state=state,
                    created_at=record.created_at,
                    job=await self._ephemeral.load_snapshot(record.snapshot_ref),
                    saved_result=saved,
                    snapshot_ref=record.snapshot_ref,
                )
            return None

    async def renew(self, lease: JobLease) -> bool:
        with _redis_errors():
            return await self._durable.renew(lease)

    async def mark_dispatching(self, lease: JobLease) -> bool:
        with _redis_errors():
            return await self._durable.mark_dispatching(lease)

    async def finish(self, lease: JobLease, result: TerminalResult) -> bool:
        """Сначала ответ, затем итог. ЛК видит операцию завершённой только после второго шага."""
        with _redis_errors():
            answer_ref = ""
            if result.status == "done":
                answer_ref = await self._ephemeral.save_answer(result, lease.generation)
            saved = await self._durable.finish(lease, result, answer_ref, self._clock())
        # Уборка: при сбое ключи удалит срок хранения.
        with suppress(RedisError, OSError):
            if saved:
                await self._ephemeral.drop(lease.snapshot_ref)
            elif answer_ref:
                await self._ephemeral.drop(answer_ref)
        return saved

    async def aclose(self) -> None:
        with suppress(RedisError, OSError):
            await self._ephemeral.aclose()
        with suppress(RedisError, OSError):
            await self._durable.aclose()
