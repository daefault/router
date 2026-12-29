"""Общий набор для хранилища операций: в памяти и на двух настоящих Redis.

Redis-часть запускается, когда заданы REDIS_TEST_EPHEMERAL_URL и REDIS_TEST_DURABLE_URL.
Ключи лежат под своим именем для каждого теста и удаляются после него, чужие данные
в том же Redis тесты не трогают.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
import os
import unittest
import uuid

from fastapi.testclient import TestClient
from redis.asyncio import Redis

from app.application.ports import OperationStorePort, StoreUnavailableError
from app.container import RouterContainer
from app.core.config import RouterSettings
from app.domain.models import RouterJob, TerminalResult, Usage, utc_now
from app.domain.operation import JobLease
from app.infrastructure.memory_store import InMemoryOperationStore
from app.infrastructure.mock_provider import MockProviderAdapter
from app.infrastructure.redis.operation_store import RedisOperationStore
from app.main import create_app
from tests.support import Clock, headers, make_container, make_settings

EPHEMERAL_URL = os.environ.get("REDIS_TEST_EPHEMERAL_URL")
DURABLE_URL = os.environ.get("REDIS_TEST_DURABLE_URL")
CANARY = "CANARY-4471 +7 900 000-00-00"
LEASE_SECONDS = 0.2


def new_job(text: str = CANARY) -> RouterJob:
    return RouterJob(
        request_id=str(uuid.uuid4()),
        chat_id="chat-1",
        actor_id="user-1",
        text=text,
        allowed_model_ids=("demo-model",),
    )


def done(job: RouterJob, answer: str = "Ответ") -> TerminalResult:
    return TerminalResult(
        job.request_id, job.chat_id, "done", "demo-model", answer, Usage(3, None)
    )


class StoreContract:
    """Проверки, одинаковые для обоих хранилищ."""

    settings: RouterSettings
    make_store: Callable[..., OperationStorePort]

    async def save_answer_only(
        self, store: OperationStorePort, lease: JobLease, result: TerminalResult
    ) -> None:
        raise NotImplementedError

    async def lose_answer(self, store: OperationStorePort, request_id: str) -> None:
        raise NotImplementedError

    async def lose_snapshot(self, store: OperationStorePort, request_id: str) -> None:
        raise NotImplementedError

    async def status(self, store: OperationStorePort, job: RouterJob, **changes: str) -> str:
        query = {"actor_id": job.actor_id, "fingerprint": "f", **changes}
        return (await store.lookup(request_id=job.request_id, **query)).status

    async def container(
        self, store: OperationStorePort, model: MockProviderAdapter
    ) -> RouterContainer:
        container = make_container(settings=self.settings, store=store, provider_adapter=model)
        await container.processor.refresh_catalog()
        return container

    async def test_repeat_conflict_and_foreign_user_keep_one_task(self) -> None:
        store, job = self.make_store(), new_job()
        self.assertEqual(await self.status(store, job), "miss")
        self.assertEqual((await store.submit(job, "f")).status, "created")
        self.assertEqual((await store.submit(job, "f")).status, "pending")
        self.assertEqual((await store.submit(job, "other")).status, "conflict")
        # Чужому пользователю не говорим даже о том, что содержимое другое.
        foreign = replace(job, actor_id="user-2")
        self.assertEqual((await store.submit(foreign, "other")).status, "not_found")
        self.assertEqual(await store.waiting_count(), 1)
        lease = await store.next_lease("w1")
        assert lease is not None
        self.assertEqual(lease.job, job)
        self.assertIsNone(await store.next_lease("w1"))

    async def test_parallel_submits_of_one_request_create_one_task(self) -> None:
        store, job = self.make_store(), new_job()
        views = await asyncio.gather(*(store.submit(job, "f") for _ in range(10)))
        self.assertEqual(sorted(view.status for view in views), ["created"] + ["pending"] * 9)
        self.assertEqual(await store.waiting_count(), 1)

    async def test_queue_limit_counts_only_waiting_tasks(self) -> None:
        store = self.make_store()
        first = new_job()
        await store.submit(first, "f")
        for _ in range(self.settings.max_pending_jobs - 1):
            self.assertEqual((await store.submit(new_job(), "f")).status, "created")
        self.assertEqual((await store.submit(new_job(), "f")).status, "queue_full")
        self.assertEqual((await store.submit(first, "f")).status, "pending")
        self.assertIsNotNone(await store.next_lease("w1"))
        self.assertEqual((await store.submit(new_job(), "f")).status, "created")
        self.assertEqual((await store.submit(new_job(), "f")).status, "queue_full")

    async def test_result_is_stored_and_expires(self) -> None:
        clock = Clock()
        store, job = self.make_store(clock), new_job()
        await store.submit(job, "f")
        lease = await store.next_lease("w1")
        assert lease is not None
        self.assertTrue(await store.mark_dispatching(lease))
        self.assertTrue(await store.finish(lease, done(job)))
        view = await store.lookup(request_id=job.request_id, actor_id="user-1")
        self.assertEqual((view.status, view.result), ("terminal", done(job)))
        self.assertEqual(await store.waiting_count(), 0)
        clock.advance(600)
        self.assertEqual(await self.status(store, job), "expired")
        self.assertEqual((await store.submit(job, "f")).status, "expired")
        clock.advance(24 * 60 * 60 - 600)
        self.assertEqual(await self.status(store, job), "miss")
        self.assertEqual((await store.submit(job, "f")).status, "created")

    async def test_failed_result_keeps_code_and_fixed_message(self) -> None:
        store, job = self.make_store(), new_job()
        await store.submit(job, "f")
        lease = await store.next_lease("w1")
        assert lease is not None
        failed = TerminalResult(
            job.request_id,
            job.chat_id,
            "failed",
            error_code="TIMEOUT",
            error_message="Operation deadline exceeded",
        )
        self.assertTrue(await store.finish(lease, failed))
        view = await store.lookup(request_id=job.request_id, actor_id="user-1")
        assert view.result is not None
        self.assertEqual(view.result.error_code, "TIMEOUT")
        self.assertEqual(view.result.error_message, "Operation deadline exceeded")

    async def test_lost_answer_gives_expired_not_second_run(self) -> None:
        store, job = self.make_store(), new_job()
        await store.submit(job, "f")
        lease = await store.next_lease("w1")
        assert lease is not None
        await store.finish(lease, done(job))
        await self.lose_answer(store, job.request_id)
        self.assertEqual(await self.status(store, job), "expired")
        self.assertEqual((await store.submit(job, "f")).status, "expired")

    # Падение обработчика. Аренда укорочена, чтобы не ждать.

    async def test_crash_while_running_repeats_job_and_blocks_old_worker(self) -> None:
        store, job = self.make_store(), new_job()
        await store.submit(job, "f")
        crashed = await store.next_lease("w1")
        assert crashed is not None
        self.assertIsNone(await store.next_lease("w2"))
        await asyncio.sleep(LEASE_SECONDS * 1.5)

        taken = await store.next_lease("w2")
        assert taken is not None
        self.assertEqual((taken.state, taken.generation, taken.job), ("running", 2, job))
        self.assertFalse(await store.renew(crashed))
        self.assertFalse(await store.mark_dispatching(crashed))
        self.assertFalse(await store.finish(crashed, done(job, "Поздний ответ")))
        self.assertEqual(await self.status(store, job), "pending")

        self.assertTrue(await store.mark_dispatching(taken))
        self.assertTrue(await store.finish(taken, done(job)))
        view = await store.lookup(request_id=job.request_id, actor_id="user-1")
        self.assertEqual(view.result, done(job))

    async def test_crash_during_model_call_never_calls_model_again(self) -> None:
        store, job, model = self.make_store(), new_job(), MockProviderAdapter()
        await store.submit(job, "f")
        crashed = await store.next_lease("w1")
        assert crashed is not None
        self.assertTrue(await store.mark_dispatching(crashed))
        await asyncio.sleep(LEASE_SECONDS * 1.5)

        container = await self.container(store, model)
        [result] = await container.build_worker("w2").drain()
        self.assertEqual((result.status, result.error_code), ("failed", "UNKNOWN_OUTCOME"))
        self.assertEqual(model.total_calls, 0)

    async def test_crash_after_answer_was_saved_returns_that_answer(self) -> None:
        store, job, model = self.make_store(), new_job(), MockProviderAdapter()
        await store.submit(job, "f")
        crashed = await store.next_lease("w1")
        assert crashed is not None
        await store.mark_dispatching(crashed)
        await self.save_answer_only(store, crashed, done(job, "Готовый ответ"))
        self.assertEqual(await self.status(store, job), "pending")
        await asyncio.sleep(LEASE_SECONDS * 1.5)

        container = await self.container(store, model)
        [result] = await container.build_worker("w2").drain()
        self.assertEqual((result.status, result.answer), ("done", "Готовый ответ"))
        view = await store.lookup(request_id=job.request_id, actor_id="user-1")
        self.assertEqual(view.result, done(job, "Готовый ответ"))
        self.assertEqual(model.total_calls, 0)

    async def test_stale_job_is_found_behind_many_active_ones(self) -> None:
        store, jobs = self.make_store(), [new_job() for _ in range(15)]
        for job in jobs:
            await store.submit(job, "f")
        leases = [await store.next_lease("w1") for _ in jobs]
        *active, stale = [lease for lease in leases if lease is not None]
        for _ in range(4):
            await asyncio.sleep(LEASE_SECONDS / 2)
            await asyncio.gather(*(store.renew(lease) for lease in active))
        taken = await store.next_lease("w2")
        assert taken is not None
        self.assertEqual(taken.request_id, stale.request_id)
        self.assertIsNone(await store.next_lease("w2"))

    async def test_long_job_keeps_its_lease(self) -> None:
        calls = 0

        class SlowModel(MockProviderAdapter):
            async def complete(self, request):  # type: ignore[no-untyped-def]
                nonlocal calls
                calls += 1
                await asyncio.sleep(LEASE_SECONDS * 4)
                return await super().complete(request)

        store, job = self.make_store(), new_job()
        await store.submit(job, "f")
        container = await self.container(store, SlowModel())
        first = asyncio.create_task(container.build_worker("w1").drain())
        await asyncio.sleep(LEASE_SECONDS / 2)
        while not first.done():
            self.assertIsNone(await store.next_lease("w2"))
            await asyncio.sleep(LEASE_SECONDS / 4)
        self.assertEqual([result.status for result in await first], ["done"])
        self.assertEqual(calls, 1)

    async def test_lost_snapshot_finishes_with_error(self) -> None:
        store, job, model = self.make_store(), new_job(), MockProviderAdapter()
        await store.submit(job, "f")
        await self.lose_snapshot(store, job.request_id)
        container = await self.container(store, model)
        [result] = await container.build_worker().drain()
        self.assertEqual((result.status, result.error_code), ("failed", "INTERNAL_ERROR"))
        self.assertEqual(model.total_calls, 0)

    async def test_parallel_workers_call_model_once_per_request(self) -> None:
        store, model = self.make_store(), MockProviderAdapter()
        jobs = [new_job() for _ in range(self.settings.max_pending_jobs)]
        for job in jobs:
            await store.submit(job, "f")
        container = await self.container(store, model)
        finished = await asyncio.gather(
            *(container.build_worker(f"w{index}").drain() for index in range(5))
        )
        self.assertEqual(sum(len(part) for part in finished), len(jobs))
        self.assertEqual(model.total_calls, len(jobs))
        self.assertEqual(
            sorted(request.request_id for request in model.last_requests),
            sorted(job.request_id for job in jobs),
        )


class MemoryStoreTest(StoreContract, unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.settings = make_settings(max_pending_jobs=20, worker_lease_seconds=LEASE_SECONDS)

    def make_store(self, clock: Callable = utc_now) -> InMemoryOperationStore:
        return InMemoryOperationStore(self.settings, clock=clock)

    async def save_answer_only(self, store, lease, result) -> None:  # type: ignore[no-untyped-def]
        store._answers[(lease.request_id, lease.generation)] = result

    async def lose_answer(self, store, request_id) -> None:  # type: ignore[no-untyped-def]
        store.drop_answer(request_id)

    async def lose_snapshot(self, store, request_id) -> None:  # type: ignore[no-untyped-def]
        store.drop_snapshot(request_id)


@unittest.skipUnless(
    EPHEMERAL_URL and DURABLE_URL,
    "REDIS_TEST_EPHEMERAL_URL и REDIS_TEST_DURABLE_URL не заданы",
)
class RedisStoreTest(StoreContract, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.settings = make_settings(
            max_pending_jobs=20,
            worker_lease_seconds=LEASE_SECONDS,
            redis_ephemeral_url=EPHEMERAL_URL,
            redis_durable_url=DURABLE_URL,
        )
        self.namespace = f"router-test-{uuid.uuid4().hex}"
        self.ephemeral = Redis.from_url(str(EPHEMERAL_URL), decode_responses=True)
        self.durable = Redis.from_url(str(DURABLE_URL), decode_responses=True)

    async def asyncTearDown(self) -> None:
        for client in (self.ephemeral, self.durable):
            for key in await self.keys(client):
                await client.delete(key)
            await client.aclose()

    async def keys(self, client: Redis, kind: str = "") -> list[str]:
        return [key async for key in client.scan_iter(f"{self.namespace}:{kind}*", count=1000)]

    def make_store(self, clock: Callable = utc_now) -> RedisOperationStore:
        return RedisOperationStore(
            ephemeral=self.ephemeral,
            durable=self.durable,
            settings=self.settings,
            clock=clock,
            namespace=self.namespace,
        )

    async def save_answer_only(self, store, lease, result) -> None:  # type: ignore[no-untyped-def]
        await store._ephemeral.save_answer(result, lease.generation)

    async def lose_answer(self, store, request_id) -> None:  # type: ignore[no-untyped-def]
        await self.ephemeral.delete(*await self.keys(self.ephemeral, f"answer:{request_id}"))

    async def lose_snapshot(self, store, request_id) -> None:  # type: ignore[no-untyped-def]
        await self.ephemeral.delete(*await self.keys(self.ephemeral, f"snapshot:{request_id}"))

    async def durable_dump(self) -> str:
        parts = []
        for key in await self.keys(self.durable):
            parts.append(key)
            if await self.durable.type(key) == "stream":
                parts.append(str(await self.durable.xrange(key)))
            else:
                parts.append(str(await self.durable.hgetall(key)))
        return "\n".join(parts)

    async def test_durable_redis_has_no_text_at_any_stage(self) -> None:
        store, job = self.make_store(), new_job()
        await store.submit(job, "f")
        self.assertEqual(
            [fields for _, fields in await self.durable.xrange(f"{self.namespace}:jobs:v1")],
            [{"request_id": job.request_id}],
        )
        dumps = [await self.durable_dump()]
        lease = await store.next_lease("w1")
        assert lease is not None
        dumps.append(await self.durable_dump())
        await store.mark_dispatching(lease)
        dumps.append(await self.durable_dump())
        await store.finish(lease, done(job, "ANSWER-CANARY"))
        dumps.append(await self.durable_dump())
        for dump, state in zip(dumps, ("queued", "running", "dispatching", "terminal"), strict=True):
            self.assertIn(state, dump)
            self.assertNotIn("CANARY", dump)
            self.assertNotIn("+7 900", dump)

    async def test_text_lives_in_ephemeral_with_ttl_and_is_removed_after_finish(self) -> None:
        store, job = self.make_store(), new_job()
        await store.submit(job, "f")
        await store.submit(job, "other")  # отклонённая попытка не оставляет снимка
        [snapshot] = await self.keys(self.ephemeral)
        self.assertTrue(0 < await self.ephemeral.ttl(snapshot) <= 600)
        [operation] = await self.keys(self.durable, "op:")
        self.assertTrue(86000 < await self.durable.ttl(operation) <= 86400)
        lease = await store.next_lease("w1")
        assert lease is not None
        await store.finish(lease, done(job))
        [answer] = await self.keys(self.ephemeral)
        self.assertIn(":answer:", answer)
        self.assertTrue(0 < await self.ephemeral.ttl(answer) <= 600)

    async def test_task_is_acknowledged_only_with_saved_result(self) -> None:
        store, job = self.make_store(), new_job()
        stream = f"{self.namespace}:jobs:v1"
        await store.submit(job, "f")
        lease = await store.next_lease("w1")
        assert lease is not None
        await store.mark_dispatching(lease)
        self.assertEqual((await self.durable.xpending(stream, "router-workers"))["pending"], 1)
        await store.finish(lease, done(job))
        self.assertEqual((await self.durable.xpending(stream, "router-workers"))["pending"], 0)
        self.assertEqual(await self.durable.xlen(stream), 0)

    async def test_unavailable_durable_redis_reports_store_error(self) -> None:
        broken = Redis.from_url("redis://127.0.0.1:1/0", decode_responses=True)
        store = RedisOperationStore(
            ephemeral=self.ephemeral,
            durable=broken,
            settings=self.settings,
            namespace=self.namespace,
        )
        self.assertFalse(await store.is_ready())
        with self.assertRaises(StoreUnavailableError):
            await store.submit(new_job(), "f")
        await broken.aclose()

    async def test_api_and_worker_share_only_redis(self) -> None:
        """Две отдельные сборки, как два процесса. Перезапуск API ответ не теряет."""
        await asyncio.to_thread(self._run_split_processes)

    def _run_split_processes(self) -> None:
        def container(model: MockProviderAdapter | None = None) -> RouterContainer:
            store = RedisOperationStore(
                ephemeral=Redis.from_url(str(EPHEMERAL_URL), decode_responses=True),
                durable=Redis.from_url(str(DURABLE_URL), decode_responses=True),
                settings=self.settings,
                namespace=self.namespace,
            )
            return make_container(settings=self.settings, store=store, provider_adapter=model)

        async def work(model: MockProviderAdapter) -> int:
            worker = container(model)
            await worker.processor.refresh_catalog()
            finished = await worker.build_worker().drain()
            await worker.aclose()
            return len(finished)

        payload = {
            "request_id": str(uuid.uuid4()),
            "chat_id": "chat-1",
            "text": CANARY,
            "allowed_model_ids": ["demo-model"],
        }
        url = f"/v1/requests/{payload['request_id']}"
        model = MockProviderAdapter()
        with TestClient(create_app(container())) as client:
            self.assertEqual(client.get("/health/ready").status_code, 200)
            first = client.post("/v1/requests", json=payload, headers=headers())
            self.assertEqual(first.status_code, 202)
            self.assertEqual(client.get(url, headers=headers()).json()["status"], "pending")
        self.assertEqual(asyncio.run(work(model)), 1)
        with TestClient(create_app(container())) as client:
            answer = client.get(url, headers=headers())
            self.assertEqual(answer.json()["status"], "done")
            self.assertIn("<PHONE_1>", answer.json()["answer"])
            repeat = client.post("/v1/requests", json=payload, headers=headers())
            self.assertEqual((repeat.status_code, repeat.json()), (200, answer.json()))
        self.assertEqual(asyncio.run(work(model)), 0)
        self.assertEqual(model.total_calls, 1)


if __name__ == "__main__":
    unittest.main()
