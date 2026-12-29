"""Приём запросов Router: коды, проверки, повторы и лимиты."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
import json
from typing import Any
import uuid

from fastapi.testclient import TestClient
import pytest

from app.api.v1.routes import SubmitRequestDTO
from app.container import RouterContainer
from app.domain.operation import request_fingerprint
from app.infrastructure.dlp_stub import StubDlpClient
from app.main import create_app
from tests.support import Clock, headers, make_container, make_settings

USER_1 = "user-1"
USER_2 = "user-2"


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def container(clock: Clock) -> RouterContainer:
    return make_container(clock=clock)


@pytest.fixture
def client(container: RouterContainer) -> Iterator[TestClient]:
    with TestClient(create_app(container)) as test_client:
        yield test_client


def waiting(container: RouterContainer) -> int:
    return asyncio.run(container.store.waiting_count())


def drain(container: RouterContainer) -> None:
    asyncio.run(container.build_worker().drain())


def make_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "request_id": str(uuid.uuid4()),
        "chat_id": "chat-1",
        "text": "Позвони по номеру +7 900 000-00-00",
        "context": [],
        "attachments": [],
        "model_preference": {"mode": "auto"},
        "allowed_model_ids": ["demo-model"],
    }
    payload.update(overrides)
    return payload


def post(client: TestClient, payload: dict[str, Any], owner: str = USER_1) -> Any:
    return client.post("/v1/requests", json=payload, headers=headers(owner))


def get(client: TestClient, payload: dict[str, Any], owner: str = USER_1) -> Any:
    return client.get(f"/v1/requests/{payload['request_id']}", headers=headers(owner))


def test_new_request_is_accepted(client: TestClient, container: RouterContainer) -> None:
    payload = make_payload()
    response = post(client, payload)
    assert response.status_code == 202
    assert response.json() == {
        "request_id": payload["request_id"],
        "chat_id": "chat-1",
        "status": "pending",
    }
    assert response.headers["cache-control"] == "no-store"
    assert waiting(container) == 1


def test_exact_repeat_returns_current_state(
    client: TestClient, container: RouterContainer
) -> None:
    payload = make_payload()
    assert post(client, payload).status_code == 202
    response = post(client, payload)
    assert response.status_code == 200
    assert response.json()["status"] == "pending"
    assert waiting(container) == 1


def test_foreign_user_gets_not_found_without_content_comparison(client: TestClient) -> None:
    payload = make_payload()
    assert post(client, payload, USER_1).status_code == 202
    changed = dict(payload, text="Другой текст")
    response = post(client, changed, USER_2)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


def test_changed_content_gets_conflict(client: TestClient) -> None:
    payload = make_payload()
    assert post(client, payload).status_code == 202
    response = post(client, dict(payload, text="Другой текст"))
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "CONFLICT"


def test_malformed_json_is_bad_request(client: TestClient) -> None:
    response = client.post(
        "/v1/requests",
        content=b"{not-json",
        headers=headers(),
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_REQUEST"


def test_extra_field_is_rejected_without_echoing_input(client: TestClient) -> None:
    payload = make_payload(extra="secret-input")
    response = post(client, payload)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_REQUEST"
    assert "secret-input" not in json.dumps(response.json(), ensure_ascii=False)


def test_required_model_outside_allowed_is_rejected(client: TestClient) -> None:
    payload = make_payload(
        model_preference={"mode": "required", "model_id": "model-b"},
        allowed_model_ids=["demo-model"],
    )
    response = post(client, payload)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "MODEL_FORBIDDEN"


def test_empty_allowed_model_list_is_rejected(client: TestClient) -> None:
    response = post(client, make_payload(allowed_model_ids=[]))
    assert response.status_code == 422


def test_text_of_65536_bytes_is_accepted(client: TestClient) -> None:
    assert post(client, make_payload(text="a" * 65536)).status_code == 202


def test_text_of_65537_bytes_is_rejected(client: TestClient, container: RouterContainer) -> None:
    payload = make_payload(text="a" * 65537)
    response = post(client, payload)
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"
    assert waiting(container) == 0
    assert get(client, payload).status_code == 404


def test_21st_context_message_is_rejected(client: TestClient) -> None:
    payload = make_payload(
        context=[{"role": "user", "content": "a"} for _ in range(21)],
    )
    response = post(client, payload)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_REQUEST"


def test_5th_attachment_is_rejected(client: TestClient) -> None:
    payload = make_payload(
        attachments=[{"attachment_id": f"att-{i}", "text": "a"} for i in range(5)],
    )
    response = post(client, payload)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_REQUEST"


def test_20_context_messages_and_4_attachments_are_accepted(client: TestClient) -> None:
    payload = make_payload(
        context=[{"role": "user", "content": "a"} for _ in range(20)],
        attachments=[{"attachment_id": f"att-{i}", "text": "a"} for i in range(4)],
    )
    response = post(client, payload)
    assert response.status_code == 202


def test_text_limit_counts_attachments_and_context(client: TestClient) -> None:
    payload = make_payload(
        text="a" * 32768,
        context=[{"role": "user", "content": "b" * 32767}],
        attachments=[{"attachment_id": "att-1", "text": "c"}],
    )
    assert post(client, payload).status_code == 202


def test_body_over_512_kib_is_rejected(client: TestClient) -> None:
    payload = make_payload(text="a" * 1)
    raw = json.dumps(payload).encode("utf-8")
    raw += b" " * (512 * 1024 + 1 - len(raw))
    response = client.post(
        "/v1/requests",
        content=raw,
        headers=headers(),
    )
    assert response.status_code == 413


def test_queue_full_on_101st_request(client: TestClient) -> None:
    for _ in range(100):
        assert post(client, make_payload()).status_code == 202
    response = post(client, make_payload())
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "RATE_LIMITED"


def test_limits_come_from_settings(clock: Clock) -> None:
    settings = make_settings(
        k1_max_raw_json_bytes=2000,
        k1_max_total_text_bytes=100,
        max_context_messages=1,
        max_attachments=1,
        max_pending_jobs=1,
    )
    with TestClient(create_app(make_container(settings=settings, clock=clock))) as client:
        message = {"role": "user", "content": "a"}
        file = {"attachment_id": "att-1", "text": "a"}
        assert post(client, make_payload(chat_id="c" * 2000)).status_code == 413
        assert post(client, make_payload(text="a" * 101)).status_code == 413
        assert post(client, make_payload(context=[message] * 2)).status_code == 422
        assert post(client, make_payload(attachments=[file] * 2)).status_code == 422
        assert post(client, make_payload()).status_code == 202
        assert post(client, make_payload()).status_code == 429


def test_token_and_owner_are_required(client: TestClient) -> None:
    payload = make_payload()
    assert post(client, payload).status_code == 202
    url = f"/v1/requests/{payload['request_id']}"
    for name in ("Authorization", "X-Actor-Id"):
        partial = {key: value for key, value in headers().items() if key != name}
        for response in (
            client.get(url, headers=partial),
            client.post("/v1/requests", json=payload, headers=partial),
        ):
            assert response.status_code == 401
            assert response.json()["error"]["code"] == "UNAUTHORIZED"


def test_foreign_and_unknown_get_is_not_found(client: TestClient) -> None:
    payload = make_payload()
    assert post(client, payload, USER_1).status_code == 202
    assert get(client, payload, USER_2).status_code == 404
    assert get(client, make_payload()).status_code == 404
    assert client.get("/v1/requests/not-a-uuid", headers=headers()).status_code == 404


def test_result_is_available_and_has_no_store(
    client: TestClient, container: RouterContainer
) -> None:
    payload = make_payload()
    assert post(client, payload).status_code == 202
    drain(container)
    response = get(client, payload)
    assert response.status_code == 200
    assert response.json()["status"] == "done"
    assert set(response.json()["usage"]) == {"input_tokens", "output_tokens"}
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("text", ["Обычный текст", "BLOCK_POLICY_TRIGGER"])
def test_result_expires_in_10_minutes_and_replay_protection_in_24_hours(
    client: TestClient, container: RouterContainer, clock: Clock, text: str
) -> None:
    payload = make_payload(text=text)
    assert post(client, payload).status_code == 202
    drain(container)
    clock.advance(599)
    assert post(client, payload).status_code == 200
    clock.advance(1)
    assert post(client, payload).status_code == 410
    response = get(client, payload)
    assert response.status_code == 410
    assert response.json()["error"]["code"] == "RESULT_EXPIRED"
    clock.advance(24 * 60 * 60 - 600)
    assert get(client, payload).status_code == 404
    assert post(client, payload).status_code == 202


def test_schema_defaults_produce_same_fingerprint() -> None:
    full = make_payload()
    short = {key: full[key] for key in ("request_id", "chat_id", "text", "allowed_model_ids")}
    first, second = (
        SubmitRequestDTO.model_validate(item).model_dump(mode="json") for item in (full, short)
    )
    assert request_fingerprint(first, "k") == request_fingerprint(second, "k")
    assert request_fingerprint(first, "k") != request_fingerprint(first, "other-key")


def test_ready_needs_dlp_and_both_redis(clock: Clock) -> None:
    dlp = StubDlpClient()
    container = make_container(dlp_client=dlp, clock=clock)
    with TestClient(create_app(container)) as client:
        assert client.get("/health/ready").status_code == 200
        dlp.set_ready(False)
        assert client.get("/health/ready").status_code == 503
        response = post(client, make_payload())
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
        dlp.set_ready(True)
        container.store.ready = False  # type: ignore[attr-defined]
        assert client.get("/health/ready").status_code == 503
        assert post(client, make_payload()).status_code == 503
        assert client.get("/health/live").json() == {"status": "ok"}


def test_unreachable_redis_gives_503_and_keeps_live(clock: Clock) -> None:
    from app.infrastructure.redis.operation_store import RedisOperationStore

    # Порт 1 закрыт: настоящий клиент Redis получает отказ в соединении.
    settings = make_settings(
        redis_ephemeral_url="redis://127.0.0.1:1/0", redis_durable_url="redis://127.0.0.1:1/0"
    )
    store = RedisOperationStore.from_settings(settings)
    with TestClient(create_app(make_container(settings=settings, store=store))) as client:
        assert client.get("/health/live").status_code == 200
        assert client.get("/health/ready").status_code == 503
        payload = make_payload()
        assert post(client, payload).status_code == 503
        assert get(client, payload).status_code == 503
