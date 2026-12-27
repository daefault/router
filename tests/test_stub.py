"""Заглушка DLP по interop K2 1.0.0."""

from __future__ import annotations

import time
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

from dlp_stub.config import StubSettings
from dlp_stub.main import create_app


def make_settings(mode: str = "mask", processing_s: float = 0.0) -> StubSettings:
    return StubSettings(
        mode=mode,
        token="test-dlp-token",
        processing_s=processing_s,
        result_ttl_s=1800,
        tombstone_ttl_s=86400,
        max_fragments=25,
        max_body_bytes=524288,
        max_text_bytes=65536,
        log_level="INFO",
    )


def make_client(settings: StubSettings) -> TestClient:
    return TestClient(create_app(settings=settings, configure_logging=False))


def check_payload(text: str = "Позвони +7 900 000-00-00") -> dict[str, Any]:
    return {
        "request_id": str(uuid.uuid4()),
        "fragments": [{"id": "m", "text": text}],
    }


def headers() -> dict[str, str]:
    return {"Authorization": "Bearer test-dlp-token"}


def test_mask_returns_new_interop_shape_and_phone_token() -> None:
    with make_client(make_settings()) as client:
        response = client.post("/interop/v1/check", json=check_payload(), headers=headers())
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "done"
    assert body["verdict"] == "mask"
    assert body["fragments"] == [{"id": "m", "text": "Позвони <PHONE_1>"}]
    assert body["incident"] == {"detected": True, "entity_counts": {"phone": 1}}
    assert "expires_at" in body


def test_post_202_then_poll_pending_and_done() -> None:
    settings = make_settings(processing_s=0.15)
    with make_client(settings) as client:
        created = client.post("/interop/v1/check", json=check_payload(), headers=headers())
        assert created.status_code == 202
        assert created.json()["status"] == "pending"
        request_id = created.json()["request_id"]
        pending = client.get(f"/interop/v1/check/{request_id}", headers=headers())
        assert pending.status_code == 200
        assert pending.json()["status"] == "pending"
        time.sleep(0.2)
        done = client.get(f"/interop/v1/check/{request_id}", headers=headers())
        assert done.status_code == 200
        assert done.json()["status"] == "done"


def test_failed_mode_is_returned_on_get() -> None:
    with make_client(make_settings(mode="fail")) as client:
        created = client.post("/interop/v1/check", json=check_payload(), headers=headers())
        assert created.status_code == 202
        request_id = created.json()["request_id"]
        failed = client.get(f"/interop/v1/check/{request_id}", headers=headers())
    assert failed.status_code == 200
    assert failed.json()["status"] == "failed"
    assert failed.json()["request_id"] == request_id


def test_unavailable_mode_returns_503_everywhere() -> None:
    with make_client(make_settings(mode="unavailable")) as client:
        response = client.post("/interop/v1/check", json=check_payload(), headers=headers())
        health = client.get("/health/ready")
    assert response.status_code == 503
    assert health.status_code == 503


def test_health_ready() -> None:
    with make_client(make_settings()) as client:
        response = client.get("/health/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_token_is_required() -> None:
    with make_client(make_settings()) as client:
        missing = client.post("/interop/v1/check", json=check_payload())
        wrong = client.post(
            "/interop/v1/check",
            json=check_payload(),
            headers={"Authorization": "Bearer wrong"},
        )
    assert missing.status_code == 401
    assert wrong.status_code == 401


def test_package_text_limit_is_413() -> None:
    with make_client(make_settings()) as client:
        response = client.post(
            "/interop/v1/check",
            json=check_payload("a" * 65537),
            headers=headers(),
        )
    assert response.status_code == 413


def test_old_mask_endpoint_is_gone() -> None:
    with make_client(make_settings()) as client:
        response = client.post("/v1/mask", json={"task_id": "x", "text": "y"})
    assert response.status_code == 404


def test_block_mode_is_not_supported() -> None:
    with pytest.raises(ValueError):
        make_client(make_settings(mode="block"))
