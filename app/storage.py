"""Хранение запросов, отпечатков и очереди в Redis.

Ключи:
  router:queue                 - очередь request_id (LPUSH / BRPOP)
  router:req:{id}              - запись запроса и результат
  router:req:{id}:fingerprint  - владелец и HMAC-отпечаток, живёт 24 часа

Текст хранится только в записи запроса и очищается при завершении операции.
Отпечаток не содержит текста.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from collections.abc import Callable
from typing import Any

from redis.exceptions import WatchError

log = logging.getLogger(__name__)

QUEUE_KEY = "router:queue"


def request_key(request_id: str) -> str:
    return f"router:req:{request_id}"


def fingerprint_key(request_id: str) -> str:
    return f"router:req:{request_id}:fingerprint"


def canonical_snapshot(payload: dict[str, Any]) -> str:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def request_fingerprint(payload: dict[str, Any], hmac_key: str) -> str:
    return hmac.new(
        hmac_key.encode("utf-8"),
        canonical_snapshot(payload).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def new_record(
    *,
    request_id: str,
    chat_id: str,
    owner: str,
    text: str,
    context: list[dict[str, Any]],
    attachments: list[dict[str, Any]],
    model_preference: dict[str, Any],
    allowed_model_ids: list[str],
    fingerprint: str,
    now_iso: str,
) -> dict[str, Any]:
    return {
        "request_id": request_id,
        "chat_id": chat_id,
        "owner": owner,
        "text": text,
        "context": context,
        "attachments": attachments,
        "model_preference": model_preference,
        "allowed_model_ids": allowed_model_ids,
        "fingerprint": fingerprint,
        "status": "pending",
        "stage": None,
        "created_at": now_iso,
        "updated_at": now_iso,
    }


def save_request(client: Any, record: dict[str, Any], ttl_s: int) -> None:
    client.set(
        request_key(record["request_id"]),
        json.dumps(record, ensure_ascii=False),
        ex=ttl_s,
    )


def get_request(client: Any, request_id: str) -> dict[str, Any] | None:
    raw = client.get(request_key(request_id))
    return json.loads(raw) if raw else None


def save_fingerprint(
    client: Any,
    request_id: str,
    owner: str,
    fingerprint: str,
    ttl_s: int,
) -> None:
    client.set(
        fingerprint_key(request_id),
        json.dumps({"owner": owner, "fingerprint": fingerprint}, ensure_ascii=False),
        ex=ttl_s,
    )


def get_fingerprint(client: Any, request_id: str) -> dict[str, Any] | None:
    raw = client.get(fingerprint_key(request_id))
    return json.loads(raw) if raw else None


def update_request(
    client: Any,
    request_id: str,
    mutate: Callable[[dict[str, Any]], None],
    ttl_s: int,
    retries: int = 5,
) -> dict[str, Any] | None:
    """Атомарное обновление записи через WATCH/MULTI."""
    key = request_key(request_id)
    for _ in range(retries):
        with client.pipeline() as pipe:
            try:
                pipe.watch(key)
                raw = pipe.get(key)
                if raw is None:
                    pipe.unwatch()
                    return None
                record = json.loads(raw)
                mutate(record)
                pipe.multi()
                pipe.set(key, json.dumps(record, ensure_ascii=False), ex=ttl_s)
                pipe.execute()
                return record
            except WatchError:
                continue
    raise RuntimeError(f"Не удалось обновить запись {request_id}: высокая конкуренция")


def enqueue(client: Any, request_id: str, queue_key: str = QUEUE_KEY) -> None:
    client.lpush(queue_key, request_id)


def queue_length(client: Any, queue_key: str = QUEUE_KEY) -> int:
    return int(client.llen(queue_key))


def create_operation(
    client: Any,
    record: dict[str, Any],
    fingerprint: dict[str, Any],
    *,
    queue_key: str,
    request_ttl_s: int,
    replay_ttl_s: int,
) -> None:
    """Пишет снимок, отпечаток и задачу одной транзакцией Redis."""
    request_id = record["request_id"]
    pipe = client.pipeline(transaction=True)
    pipe.set(
        request_key(request_id),
        json.dumps(record, ensure_ascii=False),
        ex=request_ttl_s,
    )
    pipe.set(
        fingerprint_key(request_id),
        json.dumps(fingerprint, ensure_ascii=False),
        ex=replay_ttl_s,
    )
    pipe.lpush(queue_key, request_id)
    pipe.execute()


def terminal_timestamp() -> int:
    return int(time.time())
