"""Хранение запросов и очередь в Redis.

Ключи:
  router:queue          - очередь request_id на обработку (LPUSH / BRPOP)
  router:req:{id}       - JSON-запись запроса: статусы, результат (K1)
  router:req:{id}:map   - карта замен (placeholder_map) для будущего
                          восстановления ответа (RT05). Никогда не возвращается
                          по K1 и не попадает в логи (правило K2, пункт 3).
"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Callable

from redis.exceptions import WatchError

log = logging.getLogger(__name__)

QUEUE_KEY = "router:queue"

# Черновые коды failed для K1. Список кодов не утверждён (Router_contracts 0.2:
# "Коды в примерах условные, список кодов ещё не утверждён"). Финальную таблицу
# утверждает Мальцев с архитектором.
CODE_TIMEOUT = "TIMEOUT"


def request_key(request_id: str) -> str:
    return f"router:req:{request_id}"


def map_key(request_id: str) -> str:
    return f"router:req:{request_id}:map"


def text_sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def new_record(
    request_id: str,
    chat_id: str,
    owner: str,
    text: str,
    context: list[dict],
    model_preference: dict,
    now_iso: str,
) -> dict:
    """Запись запроса для Redis. Сырой текст хранится не дольше REQUEST_RAW_TTL_S."""
    return {
        "request_id": request_id,
        "chat_id": chat_id,
        "owner": owner,
        "text": text,
        "context": context,
        "model_preference": model_preference,
        "text_sha": text_sha(text),
        "status": "pending",
        "stage": None,
        "created_at": now_iso,
        "updated_at": now_iso,
    }


def save_request(client, record: dict, ttl_s: int) -> None:
    client.set(
        request_key(record["request_id"]),
        json.dumps(record, ensure_ascii=False),
        ex=ttl_s,
    )


def get_request(client, request_id: str) -> dict | None:
    raw = client.get(request_key(request_id))
    return json.loads(raw) if raw else None


def update_request(
    client,
    request_id: str,
    mutate: Callable[[dict], None],
    ttl_s: int,
    retries: int = 5,
) -> dict | None:
    """Атомарное обновление записи (WATCH/MULTI), чтобы API и воркер не затирали друг друга."""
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
    raise RuntimeError(f"Не удалось обновить запись {request_id}: высокая конкуренция записей")


def save_map(client, request_id: str, map_data: dict, ttl_s: int) -> None:
    client.set(map_key(request_id), json.dumps(map_data, ensure_ascii=False), ex=ttl_s)


def get_map(client, request_id: str) -> dict | None:
    raw = client.get(map_key(request_id))
    return json.loads(raw) if raw else None


def delete_map(client, request_id: str) -> None:
    client.delete(map_key(request_id))


def enqueue(client, request_id: str) -> None:
    client.lpush(QUEUE_KEY, request_id)


def queue_length(client) -> int:
    return client.llen(QUEUE_KEY)
