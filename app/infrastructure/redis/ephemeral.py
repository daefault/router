"""Временный Redis: снимки запросов и готовые ответы. На диск не пишет."""

from __future__ import annotations

from collections.abc import Awaitable
from dataclasses import asdict
import json
from typing import cast
import uuid

from redis.asyncio import Redis

from app.domain.models import (
    Attachment,
    Message,
    ModelPreference,
    RouterJob,
    TerminalResult,
    Usage,
)


def _dump(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class EphemeralStore:
    def __init__(
        self,
        client: Redis,
        *,
        namespace: str,
        request_ttl_seconds: int,
        result_ttl_seconds: int,
    ) -> None:
        self._redis = client
        self._namespace = namespace
        self._request_ttl = request_ttl_seconds
        self._result_ttl = result_ttl_seconds

    async def ping(self) -> None:
        await cast(Awaitable[bool], self._redis.ping())

    async def aclose(self) -> None:
        await self._redis.aclose()

    async def drop(self, ref: str) -> None:
        await self._redis.delete(ref)

    async def save_snapshot(self, job: RouterJob) -> str:
        # У каждой попытки свой ключ: одновременный POST с тем же ID и другим
        # текстом получит 409, но чужой снимок не перезапишет.
        ref = f"{self._namespace}:snapshot:{job.request_id}:{uuid.uuid4().hex}"
        await self._redis.set(ref, _dump(asdict(job)), ex=self._request_ttl)
        return ref

    async def load_snapshot(self, ref: str) -> RouterJob | None:
        raw = await self._redis.get(ref)
        if raw is None:
            return None
        data = json.loads(raw)
        return RouterJob(
            request_id=data["request_id"],
            chat_id=data["chat_id"],
            actor_id=data["actor_id"],
            text=data["text"],
            model_preference=ModelPreference(**data["model_preference"]),
            allowed_model_ids=tuple(data["allowed_model_ids"]),
            context=tuple(Message(**item) for item in data["context"]),
            attachments=tuple(Attachment(**item) for item in data["attachments"]),
        )

    def answer_ref(self, request_id: str, generation: int) -> str:
        return f"{self._namespace}:answer:{request_id}:{generation}"

    async def save_answer(self, result: TerminalResult, generation: int) -> str:
        ref = self.answer_ref(result.request_id, generation)
        await self._redis.set(ref, _dump(asdict(result)), ex=self._result_ttl)
        return ref

    async def load_answer(self, ref: str) -> TerminalResult | None:
        raw = await self._redis.get(ref)
        if raw is None:
            return None
        data = json.loads(raw)
        usage = data.pop("usage")
        return TerminalResult(**data, usage=Usage(**usage) if usage else None)
