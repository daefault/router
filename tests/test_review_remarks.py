"""Замечания из docs/REVIEW_SPRINT_1_2.md: по тесту на каждое.

Сейчас тесты падают и помечены xfail. После исправления strict=True сделает прогон
красным, пока метку не уберут, поэтому забыть о ней нельзя.
"""

from __future__ import annotations

import asyncio
import json
import uuid

from fastapi.testclient import TestClient
import pytest

from app.domain.models import CheckedRequest, Completion, RouterJob
from app.infrastructure.mock_provider import MockProviderAdapter
from app.main import create_app
from dlp_stub.config import StubSettings
from dlp_stub.main import create_app as create_stub_app
from tests.support import headers, make_container, make_settings, run_job


@pytest.mark.xfail(strict=True, raises=ValueError, reason="#264: в заглушке DLP нет режима block")
def test_dlp_stub_can_block() -> None:
    settings = StubSettings(
        mode="block",
        token="t",
        processing_s=0.0,
        result_ttl_s=1800,
        tombstone_ttl_s=86400,
        max_fragments=25,
        max_body_bytes=524288,
        max_text_bytes=65536,
        log_level="INFO",
    )
    with TestClient(create_stub_app(settings=settings, configure_logging=False)) as client:
        body = client.post(
            "/interop/v1/check",
            json={"request_id": "r-1", "fragments": [{"id": "m", "text": "Текст"}]},
            headers={"Authorization": "Bearer t"},
        ).json()
    assert (body["status"], body["verdict"], body["fragments"]) == ("done", "block", [])
    assert body["incident"]["detected"] is True


@pytest.mark.xfail(strict=True, raises=TimeoutError, reason="#274: у вызова модели нет срока")
def test_hanging_model_does_not_hang_operation() -> None:
    class HangingModel(MockProviderAdapter):
        async def complete(self, request: CheckedRequest) -> Completion:
            await asyncio.sleep(3600)
            raise AssertionError("unreachable")

    async def scenario() -> str:
        container = make_container(
            settings=make_settings(operation_deadline_seconds=0.3), provider_adapter=HangingModel()
        )
        await container.processor.refresh_catalog()
        job = RouterJob(str(uuid.uuid4()), "chat-1", "user-1", "Привет", allowed_model_ids=("demo-model",))
        return (await asyncio.wait_for(run_job(container, job), timeout=2)).status

    assert asyncio.run(scenario()) == "failed"


def _post_raw(body: bytes, extra_headers: dict[bytes, bytes] | None = None) -> int:
    base = {key.encode(): value.encode() for key, value in headers().items()}
    app = create_app(make_container())
    with TestClient(app, raise_server_exceptions=False) as client:
        return client.post("/v1/requests", content=body, headers={**base, **(extra_headers or {})}).status_code


def _body(text: str) -> bytes:
    payload = {
        "request_id": str(uuid.uuid4()),
        "chat_id": "chat-1",
        "text": text,
        "allowed_model_ids": ["demo-model"],
    }
    return json.dumps(payload).encode()


@pytest.mark.xfail(strict=True, reason="#1062: битый Unicode даёт 500 вместо 422")
def test_broken_unicode_is_a_client_error() -> None:
    assert _post_raw(_body("\ud800")) in (400, 422)


@pytest.mark.xfail(strict=True, reason="#1062: глубоко вложенный JSON даёт 500 вместо 400")
def test_deeply_nested_json_is_a_client_error() -> None:
    assert _post_raw(b"[" * 200_000 + b"]" * 200_000) in (400, 422)


@pytest.mark.xfail(strict=True, reason="#1062: токен не из ASCII даёт 500 вместо 401")
def test_non_ascii_token_is_unauthorized() -> None:
    assert _post_raw(_body("Привет"), {b"Authorization": "Bearer токен".encode()}) == 401
