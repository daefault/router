"""Приём запросов Router: коды, проверки, повторы и лимиты."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

from fastapi.testclient import TestClient

from app import storage
from app.api.schemas import SubmitRequest
from tests.conftest import USER_1, USER_2, FakeRedis


def make_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "request_id": str(uuid.uuid4()),
        "chat_id": "chat-1",
        "text": "Позвони по номеру +7 900 000-00-00",
        "context": [],
        "attachments": [],
        "model_preference": {"mode": "auto"},
        "allowed_model_ids": ["model-a"],
    }
    payload.update(overrides)
    return payload


def post(client: TestClient, payload: dict[str, Any], owner: str = USER_1) -> Any:
    return client.post("/v1/requests", json=payload, headers={"X-User-Id": owner})


def test_new_request_is_accepted() -> None:
    from app.api.main import create_app
    from app.config import Settings
    from tests.conftest import FakeRedis

    redis = FakeRedis()
    app = create_app(
        settings=Settings(router_hmac_key="test"),
        redis_client=redis,
        configure_logging=False,
        dlp_ready=lambda: True,
    )
    payload = make_payload()
    with TestClient(app) as client:
        response = post(client, payload)
    assert response.status_code == 202
    assert response.json() == {
        "request_id": payload["request_id"],
        "chat_id": "chat-1",
        "status": "pending",
    }
    assert response.headers["cache-control"] == "no-store"
    assert redis.llen("router:queue") == 1


def test_exact_repeat_returns_current_state(client: TestClient) -> None:
    payload = make_payload()
    assert post(client, payload).status_code == 202
    response = post(client, payload)
    assert response.status_code == 200
    assert response.json()["status"] == "pending"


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
        headers={"Content-Type": "application/json", "X-User-Id": USER_1},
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
        allowed_model_ids=["model-a"],
    )
    response = post(client, payload)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "MODEL_FORBIDDEN"


def test_empty_allowed_model_list_is_rejected(client: TestClient) -> None:
    response = post(client, make_payload(allowed_model_ids=[]))
    assert response.status_code == 422


def test_text_of_65536_bytes_is_accepted(client: TestClient, fake_redis: FakeRedis) -> None:
    payload = make_payload(text="a" * 65536)
    response = post(client, payload)
    assert response.status_code == 202
    record = storage.get_request(fake_redis, payload["request_id"])
    assert record is not None
    assert record["text"] == payload["text"]


def test_text_of_65537_bytes_is_rejected(client: TestClient, fake_redis: FakeRedis) -> None:
    payload = make_payload(text="a" * 65537)
    response = post(client, payload)
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "REQUEST_TOO_LARGE"
    assert fake_redis.llen("router:queue") == 0
    assert storage.get_request(fake_redis, payload["request_id"]) is None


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
        headers={"Content-Type": "application/json", "X-User-Id": USER_1},
    )
    assert response.status_code == 413


def test_queue_full_on_101st_request(client: TestClient) -> None:
    for _ in range(100):
        assert post(client, make_payload()).status_code == 202
    response = post(client, make_payload())
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "QUEUE_FULL"


def test_get_requires_owner(client: TestClient) -> None:
    payload = make_payload()
    assert post(client, payload).status_code == 202
    response = client.get(f"/v1/requests/{payload['request_id']}")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHORIZED"


def test_foreign_get_is_not_found(client: TestClient) -> None:
    payload = make_payload()
    assert post(client, payload, USER_1).status_code == 202
    response = client.get(
        f"/v1/requests/{payload['request_id']}",
        headers={"X-User-Id": USER_2},
    )
    assert response.status_code == 404


def test_result_is_available_and_has_no_store(client: TestClient, fake_redis: FakeRedis) -> None:
    payload = make_payload()
    assert post(client, payload).status_code == 202
    record = storage.get_request(fake_redis, payload["request_id"])
    assert record is not None
    record.update(
        {
            "status": "done",
            "answer": "Ответ: <PHONE_1>",
            "model_id": "model-a",
            "usage": {"input_tokens": 2, "output_tokens": 3},
            "result_expires_at": int(time.time()) + 600,
        }
    )
    storage.save_request(fake_redis, record, 600)
    response = client.get(
        f"/v1/requests/{payload['request_id']}",
        headers={"X-User-Id": USER_1},
    )
    assert response.status_code == 200
    assert response.json()["status"] == "done"
    assert response.json()["usage"] == {"input_tokens": 2, "output_tokens": 3}
    assert response.headers["cache-control"] == "no-store"


def test_expired_result_returns_410_on_post_and_get(
    client: TestClient,
    fake_redis: FakeRedis,
) -> None:
    payload = make_payload()
    assert post(client, payload).status_code == 202
    record = storage.get_request(fake_redis, payload["request_id"])
    assert record is not None
    record.update(
        {
            "status": "failed",
            "error": {"code": "DLP_TIMEOUT", "message": "Request could not be processed"},
            "result_expires_at": int(time.time()) - 1,
        }
    )
    storage.save_request(fake_redis, record, 600)
    assert post(client, payload).status_code == 410
    response = client.get(
        f"/v1/requests/{payload['request_id']}",
        headers={"X-User-Id": USER_1},
    )
    assert response.status_code == 410
    assert response.json()["error"]["code"] == "RESULT_EXPIRED"


def test_schema_defaults_produce_same_fingerprint() -> None:
    request_id = str(uuid.uuid4())
    first = SubmitRequest.model_validate(
        make_payload(request_id=request_id, context=[], attachments=[])
    )
    second = SubmitRequest.model_validate(
        {
            "request_id": request_id,
            "chat_id": "chat-1",
            "text": "Позвони по номеру +7 900 000-00-00",
            "model_preference": {"mode": "auto"},
            "allowed_model_ids": ["model-a"],
        }
    )
    assert first.model_dump(mode="json") == second.model_dump(mode="json")
    assert storage.request_fingerprint(first.model_dump(mode="json"), "k") == (
        storage.request_fingerprint(second.model_dump(mode="json"), "k")
    )


def test_health_live_and_ready_use_dependencies() -> None:
    from app.api.main import create_app
    from app.config import Settings
    from tests.conftest import FakeRedis

    app = create_app(
        settings=Settings(router_hmac_key="test"),
        redis_client=FakeRedis(),
        configure_logging=False,
        dlp_ready=lambda: False,
    )
    with TestClient(app) as client:
        assert client.get("/health/live").json() == {"status": "ok"}
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/health/ready").status_code == 503
        assert client.get("/readyz").status_code == 503


def test_post_is_rejected_when_dlp_is_not_ready() -> None:
    from app.api.main import create_app
    from app.config import Settings
    from tests.conftest import FakeRedis

    app = create_app(
        settings=Settings(router_hmac_key="test"),
        redis_client=FakeRedis(),
        configure_logging=False,
        dlp_ready=lambda: False,
    )
    with TestClient(app) as client:
        response = post(client, make_payload())
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
