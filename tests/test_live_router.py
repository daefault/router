"""Проверка запущенного Router по HTTP, как это делает ЛК.

ROUTER_BASE_URL=http://127.0.0.1:8000 ROUTER_K1_SERVICE_TOKEN=... pytest tests/test_live_router.py
Заглушка DLP должна работать в режиме mask. Данные синтетические.
"""

from __future__ import annotations

from collections.abc import Iterator
import os
import time
from typing import Any
import uuid

import httpx
import pytest

BASE_URL = os.environ.get("ROUTER_BASE_URL")
TOKEN = os.environ.get("ROUTER_K1_SERVICE_TOKEN", "SYNTHETIC-K1-SERVICE-TOKEN")
PHONE = "+7 900 000-00-00"
pytestmark = pytest.mark.skipif(not BASE_URL, reason="ROUTER_BASE_URL не задан")


@pytest.fixture
def router() -> Iterator[httpx.Client]:
    auth = {"Authorization": f"Bearer {TOKEN}", "X-Actor-Id": "user-live"}
    with httpx.Client(base_url=str(BASE_URL), headers=auth, timeout=10) as client:
        yield client


def _payload() -> dict[str, Any]:
    return {
        "request_id": str(uuid.uuid4()),
        "chat_id": "chat-live",
        "text": f"Перезвони на {PHONE}",
        "context": [{"role": "user", "content": f"Мой телефон {PHONE}"}],
        "allowed_model_ids": ["demo-model"],
    }


def _wait(router: httpx.Client, request_id: str, seconds: float = 30) -> dict[str, Any]:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        body = router.get(f"/v1/requests/{request_id}").json()
        if body["status"] != "pending":
            return body
        time.sleep(0.1)
    raise AssertionError("Операция не завершилась вовремя")


def test_request_goes_from_post_to_answer(router: httpx.Client) -> None:
    assert router.get("/health/ready").status_code == 200
    payload = _payload()
    accepted = router.post("/v1/requests", json=payload)
    assert (accepted.status_code, accepted.json()["status"]) == (202, "pending")

    body = _wait(router, payload["request_id"])
    assert body["status"] == "done"
    assert "<PHONE_1>" in body["answer"]
    assert PHONE not in body["answer"]

    repeat = router.post("/v1/requests", json=payload)
    assert (repeat.status_code, repeat.json()) == (200, body)
    assert router.post("/v1/requests", json={**payload, "text": "Другой"}).status_code == 409
    foreign = router.get(f"/v1/requests/{payload['request_id']}", headers={"X-Actor-Id": "other"})
    assert foreign.status_code == 404
