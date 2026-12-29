"""Постоянный Redis: состояния операций, отпечатки и очередь router:jobs:v1.

Текста запроса, ответа и исходных значений здесь нет: этот Redis пишет на диск.
Каждая смена состояния - один Lua-скрипт, поэтому она либо выполнена целиком,
либо не выполнена. Скрипты проверяют номер поколения: обработчик, у которого
задачу забрали, ничего записать не может.
"""

from __future__ import annotations

from collections.abc import Awaitable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, cast

from redis.asyncio import Redis
from redis.exceptions import ResponseError

from app.core.errors import safe_message_for
from app.domain.models import TerminalResult, Usage
from app.domain.operation import JobLease, OperationRecord, OperationState

GROUP = "router-workers"

# KEYS: операция, поток. ARGV: группа, предел очереди, сейчас (мс), срок записи (мс), request_id, поля.
_CREATE = """
local created = redis.call('HGET', KEYS[1], 'created_at')
if created and tonumber(created) + tonumber(ARGV[4]) > tonumber(ARGV[3]) then
  return {'exists', redis.call('HGETALL', KEYS[1])}
end
redis.pcall('XGROUP', 'CREATE', KEYS[2], ARGV[1], '0', 'MKSTREAM')
local waiting = redis.call('XLEN', KEYS[2]) - redis.call('XPENDING', KEYS[2], ARGV[1])[1]
if waiting >= tonumber(ARGV[2]) then
  return {'full'}
end
redis.call('DEL', KEYS[1])
redis.call('HSET', KEYS[1], unpack(ARGV, 6))
redis.call('PEXPIRE', KEYS[1], ARGV[4])
redis.call('XADD', KEYS[2], '*', 'request_id', ARGV[5])
return {'created'}
"""

# KEYS: операция, поток. ARGV: группа, запись потока, обработчик.
_CLAIM = """
local owner = redis.call('XPENDING', KEYS[2], ARGV[1], ARGV[2], ARGV[2], 1)
if #owner == 0 or owner[1][2] ~= ARGV[3] then
  return {}
end
local state = redis.call('HGET', KEYS[1], 'state')
if (not state) or state == 'terminal' then
  redis.call('XACK', KEYS[2], ARGV[1], ARGV[2])
  redis.call('XDEL', KEYS[2], ARGV[2])
  return {}
end
redis.call('HINCRBY', KEYS[1], 'generation', 1)
if state == 'queued' then
  redis.call('HSET', KEYS[1], 'state', 'running')
end
return {state, redis.call('HGETALL', KEYS[1])}
"""

# KEYS: операция, поток. ARGV: группа, запись потока, обработчик, поколение.
_RENEW = """
if redis.call('HGET', KEYS[1], 'generation') ~= ARGV[4] then
  return 0
end
redis.call('XCLAIM', KEYS[2], ARGV[1], ARGV[3], 0, ARGV[2], 'JUSTID')
return 1
"""

# KEYS: операция. ARGV: поколение.
_MARK_DISPATCHING = """
if redis.call('HGET', KEYS[1], 'generation') ~= ARGV[1]
    or redis.call('HGET', KEYS[1], 'state') ~= 'running' then
  return 0
end
redis.call('HSET', KEYS[1], 'state', 'dispatching', 'dispatch_generation', ARGV[1])
return 1
"""

# KEYS: операция, поток. ARGV: группа, запись потока, поколение, поля итога.
_FINISH = """
if redis.call('HGET', KEYS[1], 'generation') ~= ARGV[3]
    or redis.call('HGET', KEYS[1], 'state') == 'terminal' then
  return 0
end
redis.call('HSET', KEYS[1], 'state', 'terminal', unpack(ARGV, 4))
redis.call('XACK', KEYS[2], ARGV[1], ARGV[2])
redis.call('XDEL', KEYS[2], ARGV[2])
return 1
"""


def _to_ms(moment: datetime) -> int:
    return int(moment.timestamp() * 1000)


def _from_ms(value: str) -> datetime:
    return datetime.fromtimestamp(int(value) / 1000, UTC)


def _optional_int(value: str | None) -> int | None:
    return int(value) if value else None


def _decode(request_id: str, raw: Sequence[str] | Mapping[str, str]) -> OperationRecord | None:
    if not raw:
        return None
    fields = (
        dict(raw) if isinstance(raw, Mapping) else dict(zip(raw[::2], raw[1::2], strict=True))
    )
    result: TerminalResult | None = None
    if fields["state"] == "terminal":
        code = fields.get("error_code") or None
        result = TerminalResult(
            request_id=request_id,
            chat_id=fields["chat_id"],
            status=cast(Any, fields["status"]),
            model_id=fields.get("model_id") or None,
            usage=Usage(
                _optional_int(fields.get("input_tokens")),
                _optional_int(fields.get("output_tokens")),
            ),
            reason_code=fields.get("reason_code") or None,
            error_code=code,
            error_message=safe_message_for(code) if code else None,
        )
    return OperationRecord(
        request_id=request_id,
        chat_id=fields["chat_id"],
        actor_id=fields["actor_id"],
        fingerprint=fields["fingerprint"],
        created_at=_from_ms(fields["created_at"]),
        state=cast(OperationState, fields["state"]),
        generation=int(fields.get("generation", "0")),
        dispatch_generation=_optional_int(fields.get("dispatch_generation")),
        snapshot_ref=fields.get("snapshot_ref", ""),
        answer_ref=fields.get("answer_ref", ""),
        finished_at=_from_ms(fields["finished_at"]) if fields.get("finished_at") else None,
        result=result,
    )


class DurableStore:
    def __init__(
        self,
        client: Redis,
        *,
        namespace: str,
        max_waiting: int,
        replay_ttl_seconds: int,
        lease_seconds: float,
    ) -> None:
        self._redis = client
        self._namespace = namespace
        self._stream = f"{namespace}:jobs:v1"
        self._max_waiting = max_waiting
        self._replay_ttl_ms = replay_ttl_seconds * 1000
        self._lease_ms = int(lease_seconds * 1000)
        self._create = client.register_script(_CREATE)
        self._claim = client.register_script(_CLAIM)
        self._renew = client.register_script(_RENEW)
        self._mark = client.register_script(_MARK_DISPATCHING)
        self._finish = client.register_script(_FINISH)

    def _key(self, request_id: str) -> str:
        return f"{self._namespace}:op:{request_id}"

    async def ping(self) -> None:
        await cast(Awaitable[bool], self._redis.ping())

    async def aclose(self) -> None:
        await self._redis.aclose()

    async def get(self, request_id: str) -> OperationRecord | None:
        raw = await cast(Awaitable[dict[str, str]], self._redis.hgetall(self._key(request_id)))
        return _decode(request_id, raw)

    async def waiting_count(self) -> int:
        """Сколько задач ждёт обработчика. Задачи в работе сюда не входят."""
        try:
            pending = await self._redis.xpending(self._stream, GROUP)
        except ResponseError as exc:
            if "NOGROUP" not in str(exc):
                raise
            return int(await self._redis.xlen(self._stream))
        return int(await self._redis.xlen(self._stream)) - int(pending["pending"])

    async def create(
        self, record: OperationRecord, now: datetime
    ) -> tuple[str, OperationRecord | None]:
        """Состояние и задача появляются одной операцией. Ответ: created, exists или full."""
        fields: list[str | int] = [
            "state", "queued",
            "chat_id", record.chat_id,
            "actor_id", record.actor_id,
            "fingerprint", record.fingerprint,
            "created_at", _to_ms(record.created_at),
            "generation", 0,
            "snapshot_ref", record.snapshot_ref,
        ]  # fmt: skip
        reply = await self._create(
            keys=[self._key(record.request_id), self._stream],
            args=[
                GROUP, self._max_waiting, _to_ms(now), self._replay_ttl_ms,
                record.request_id, *fields,
            ],  # fmt: skip
        )
        existing = _decode(record.request_id, reply[1]) if reply[0] == "exists" else None
        return str(reply[0]), existing

    async def take(self, consumer: str, wait_seconds: float) -> tuple[str, str] | None:
        """Сначала зависшие задачи упавших обработчиков, затем новые."""
        try:
            cursor = "0-0"
            while True:
                # За один вызов Redis смотрит лишь начало списка, поэтому идём до конца.
                cursor, stale, *_ = await self._redis.xautoclaim(
                    self._stream,
                    GROUP,
                    consumer,
                    min_idle_time=self._lease_ms,
                    start_id=cursor,
                    count=1,
                )
                if stale:
                    entry_id, message = stale[0]
                    return entry_id, message["request_id"]
                if cursor == "0-0":
                    break
            fresh = await self._redis.xreadgroup(
                GROUP,
                consumer,
                {self._stream: ">"},
                count=1,
                # block=0 у Redis значит "ждать вечно", поэтому без ожидания передаём None.
                block=int(wait_seconds * 1000) or None,
            )
        except ResponseError as exc:
            if "NOGROUP" not in str(exc):
                raise
            await self._ensure_group()
            return None
        if not fresh:
            return None
        entry_id, message = fresh[0][1][0]
        return entry_id, message["request_id"]

    async def _ensure_group(self) -> None:
        try:
            await self._redis.xgroup_create(self._stream, GROUP, id="0", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def claim(
        self, consumer: str, entry_id: str, request_id: str
    ) -> tuple[OperationState, OperationRecord] | None:
        """Выдаёт задаче новое поколение. None: задача уже завершена или её забрали."""
        reply = await self._claim(
            keys=[self._key(request_id), self._stream], args=[GROUP, entry_id, consumer]
        )
        if not reply:
            return None
        record = _decode(request_id, reply[1])
        assert record is not None
        return cast(OperationState, reply[0]), record

    async def renew(self, lease: JobLease) -> bool:
        return bool(
            await self._renew(
                keys=[self._key(lease.request_id), self._stream],
                args=[GROUP, lease.entry_id, lease.consumer, lease.generation],
            )
        )

    async def mark_dispatching(self, lease: JobLease) -> bool:
        return bool(
            await self._mark(keys=[self._key(lease.request_id)], args=[lease.generation])
        )

    async def finish(
        self, lease: JobLease, result: TerminalResult, answer_ref: str, now: datetime
    ) -> bool:
        """Итог и XACK одной операцией: подтвердить задачу без сохранённого итога нельзя."""
        usage = result.usage or Usage(None, None)
        fields: dict[str, str | int | None] = {
            "status": result.status,
            "model_id": result.model_id,
            "reason_code": result.reason_code,
            "error_code": result.error_code,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "answer_ref": answer_ref,
            "finished_at": _to_ms(now),
        }
        args: list[str | int] = [GROUP, lease.entry_id, lease.generation]
        for name, value in fields.items():
            args += [name, "" if value is None else value]
        return bool(
            await self._finish(keys=[self._key(lease.request_id), self._stream], args=args)
        )
