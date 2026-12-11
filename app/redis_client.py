"""Фабрика клиента Redis (decode_responses=True: работаем со строками)."""
from __future__ import annotations

import redis


def make_redis_client(url: str) -> redis.Redis:
    return redis.Redis.from_url(url, decode_responses=True)
