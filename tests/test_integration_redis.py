"""Интеграционный тест с настоящим Redis (запускается при REDIS_TEST_URL)."""

from __future__ import annotations

import os
import time
import uuid
from typing import Any

import pytest
import redis
from fastapi.testclient import TestClient

from app import storage
from app.api.main import create_app
from app.config import Settings

REDIS_TEST_URL = os.environ.get("REDIS_TEST_URL")
pytestmark = pytest.mark.skipif(
    not REDIS_TEST_URL,
    reason="REDIS_TEST_URL не задан; нужен контейнер Redis",
)


def payload() -> dict[str, Any]:
    return {
        "request_id": str(uuid.uuid4()),
        "chat_id": "chat-integration",
        "text": "Позвони по номеру +7 900 000-00-00",
        "context": [],
        "attachments": [],
        "model_preference": {"mode": "auto"},
        "allowed_model_ids": ["model-a"],
    }


@pytest.fixture
def real_client() -> Any:
    assert REDIS_TEST_URL is not None
    redis_client = redis.Redis.from_url(REDIS_TEST_URL, decode_responses=True)
    redis_client.flushdb()
    app = create_app(
        settings=Settings(router_hmac_key="integration-key"),
        redis_client=redis_client,
        configure_logging=False,
        dlp_ready=lambda: True,
    )
    with TestClient(app) as client:
        yield client
    redis_client.close()


def post(client: TestClient, data: dict[str, Any], owner: str = "user-1") -> Any:
    return client.post("/v1/requests", json=data, headers={"X-User-Id": owner})


def test_real_redis_intake_limits_and_repeat(real_client: TestClient) -> None:
    first = payload()
    assert post(real_client, first).status_code == 202
    assert post(real_client, first).status_code == 200
    assert post(real_client, first, "user-2").status_code == 404
    assert post(real_client, dict(first, text="Другой текст")).status_code == 409

    for _ in range(99):
        assert post(real_client, payload()).status_code == 202
    assert post(real_client, payload()).status_code == 429

    record = storage.get_request(real_client.app.state.redis, first["request_id"])
    assert record is not None
    record["status"] = "failed"
    record["error"] = {"code": "DLP_TIMEOUT", "message": "Request could not be processed"}
    record["result_expires_at"] = int(time.time()) - 1
    storage.save_request(real_client.app.state.redis, record, 600)
    assert post(real_client, first).status_code == 410
    response = real_client.get(
        f"/v1/requests/{first['request_id']}",
        headers={"X-User-Id": "user-1"},
    )
    assert response.status_code == 410
