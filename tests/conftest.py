"""Общие подделки Redis и настройки тестов.

Тексты и идентификаторы синтетические; настоящие сервисы не вызываются.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.main import create_app
from app.config import Settings

USER_1 = "user-1"
USER_2 = "user-2"


class FakePipeline:
    def __init__(self, redis: FakeRedis) -> None:
        self._redis = redis
        self._queue: list[tuple[str, tuple[Any, ...]]] = []

    def __enter__(self) -> FakePipeline:
        return self

    def __exit__(self, *args: object) -> None:
        pass

    def watch(self, *keys: str) -> None:
        pass

    def unwatch(self) -> None:
        pass

    def get(self, key: str) -> Any:
        return self._redis.get(key)

    def multi(self) -> None:
        self._queue.clear()

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        self._queue.append(("set", (key, value, ex)))

    def lpush(self, key: str, value: str) -> None:
        self._queue.append(("lpush", (key, value)))

    def execute(self) -> list[Any]:
        results: list[Any] = []
        for name, args in self._queue:
            results.append(getattr(self._redis, name)(*args))
        self._queue.clear()
        return results


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, tuple[str, float | None]] = {}
        self.lists: dict[str, list[str]] = {}

    def _purge(self, key: str) -> None:
        value = self.values.get(key)
        if value is not None and value[1] is not None and time.time() >= value[1]:
            del self.values[key]

    def set(self, key: str, value: str, ex: int | None = None) -> bool:
        expiry = time.time() + ex if ex is not None else None
        self.values[key] = (value, expiry)
        return True

    def get(self, key: str) -> str | None:
        self._purge(key)
        value = self.values.get(key)
        return value[0] if value is not None else None

    def lpush(self, key: str, value: str) -> int:
        self.lists.setdefault(key, []).insert(0, value)
        return len(self.lists[key])

    def llen(self, key: str) -> int:
        return len(self.lists.get(key, []))

    def ping(self) -> bool:
        return True

    def pipeline(self, transaction: bool = True) -> FakePipeline:
        return FakePipeline(self)

    def close(self) -> None:
        pass


@pytest.fixture
def fake_redis() -> FakeRedis:
    return FakeRedis()


@pytest.fixture
def settings() -> Settings:
    return Settings(
        router_hmac_key="test-hmac-key",
        dlp_token="test-dlp-token",
        dlp_base_url="http://dlp.test",
        replay_ttl_s=86400,
        request_raw_ttl_s=600,
        result_ttl_s=600,
    )


@pytest.fixture
def client(fake_redis: FakeRedis, settings: Settings) -> Iterator[TestClient]:
    app = create_app(
        settings=settings,
        redis_client=fake_redis,
        configure_logging=False,
        dlp_ready=lambda: True,
    )
    with TestClient(app) as test_client:
        yield test_client
