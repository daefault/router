"""Общий live-набор клиента DLP по K2 1.0.0.

Адрес и токен для подключения к выбранной DLP берутся только из настроек
(DLP_BASE_URL, DLP_TOKEN). Тот же путь клиента прогоняется по HTTP-заглушке
во всех её режимах и с подменой ответа на block.

В тестах только синтетические данные. Настоящий провайдер не вызывается.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import pytest
import uvicorn
from fastapi.testclient import TestClient

from app import storage
from app.api.main import create_app
from app.config import Settings
from app.worker.dlp_client import DlpClient
from app.worker.pipeline import process_request
from dlp_stub.config import StubSettings
from dlp_stub.main import create_app as create_stub_app
from dlp_stub.store import TaskStore
from tests.conftest import FakeRedis

DLP_URL_ENV = "DLP_BASE_URL"
DLP_TOKEN_ENV = "DLP_TOKEN"
STUB_TOKEN = "synthetic-live-dlp-token"
TEXT = "Позвони по номеру +7 900 000-00-00 SYNTHETIC-LIVE-TEXT-CANARY-251"
FAILED_MESSAGE = "Request could not be processed"
external_configured = pytest.mark.skipif(
    not (os.environ.get(DLP_URL_ENV) and os.environ.get(DLP_TOKEN_ENV)),
    reason="DLP_BASE_URL/DLP_TOKEN не заданы; внешняя DLP не проверяется",
)


@dataclass(frozen=True)
class StubScenario:
    name: str
    mode: str
    processing_s: float
    expectation: str
    code: str | None = None
    deadline_s: float = 20.0
    block_override: bool = False


STUB_SCENARIOS = (
    StubScenario("allow_immediate", "allow", 0.0, "ready"),
    StubScenario("allow_polled", "allow", 0.03, "ready"),
    StubScenario("mask", "mask", 0.03, "ready"),
    StubScenario("fail", "fail", 0.03, "failed", code="DLP_UNAVAILABLE"),
    StubScenario("hang", "hang", 0.03, "failed", code="DLP_TIMEOUT", deadline_s=0.2),
    StubScenario("unavailable", "unavailable", 0.0, "failed", code="DLP_UNAVAILABLE"),
    StubScenario("block_override", "allow", 0.0, "blocked", block_override=True),
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _block_outcome(
    self: TaskStore,
    fragments: list[tuple[str, str]],
) -> dict[str, object]:
    return {
        "kind": "done",
        "verdict": "block",
        "fragments": [],
        "incident": {"detected": True, "entity_counts": {"phone": 1}},
    }


@contextmanager
def _stub_server(
    monkeypatch: pytest.MonkeyPatch,
    scenario: StubScenario,
) -> Iterator[str]:
    if scenario.block_override:
        monkeypatch.setattr(TaskStore, "_compute_outcome", _block_outcome)
    settings = StubSettings(
        mode=scenario.mode,
        token=STUB_TOKEN,
        processing_s=scenario.processing_s,
        result_ttl_s=1800,
        tombstone_ttl_s=86400,
        max_fragments=25,
        max_body_bytes=524288,
        max_text_bytes=65536,
        log_level="INFO",
    )
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(
            create_stub_app(settings=settings, configure_logging=False),
            host="127.0.0.1",
            port=port,
            log_level="warning",
            access_log=False,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not server.started:
            if not thread.is_alive():
                raise RuntimeError("DLP stub stopped before startup")
            if time.monotonic() >= deadline:
                raise RuntimeError("DLP stub did not start")
            time.sleep(0.01)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def _settings(base_url: str, token: str, deadline_s: float = 20.0) -> Settings:
    return Settings(
        router_hmac_key="synthetic-live-hmac-key",
        dlp_base_url=base_url,
        dlp_token=token,
        dlp_verify=False,
        dlp_task_deadline_s=deadline_s,
        dlp_poll_start_s=0.005,
        dlp_poll_max_s=0.01,
        dlp_poll_jitter=0.0,
        dlp_http_timeout_s=1.0,
    )


def _run_operation(
    settings: Settings,
    *,
    text: str = TEXT,
) -> tuple[Any, dict[str, Any]]:
    """Принимает запрос через API и проходит DLP-этап воркера."""
    redis = FakeRedis()
    app = create_app(
        settings=settings,
        redis_client=redis,
        configure_logging=False,
        dlp_ready=lambda: True,
    )
    request_id = str(uuid.uuid4())
    payload = {
        "request_id": request_id,
        "chat_id": "chat-live",
        "text": text,
        "context": [],
        "attachments": [],
        "model_preference": {"mode": "auto"},
        "allowed_model_ids": ["demo-model"],
    }
    with TestClient(app) as client:
        created = client.post("/v1/requests", json=payload, headers={"X-User-Id": "user-live"})
        assert created.status_code == 202
        dlp = DlpClient(
            settings.dlp_base_url,
            settings.dlp_token,
            deadline_s=settings.dlp_task_deadline_s,
            poll_start_s=settings.dlp_poll_start_s,
            poll_max_s=settings.dlp_poll_max_s,
            poll_jitter=settings.dlp_poll_jitter,
            http_timeout_s=settings.dlp_http_timeout_s,
            ca_file=settings.dlp_ca_file,
            verify=settings.dlp_verify,
        )
        try:
            process_request(redis, dlp, settings, request_id)
        finally:
            dlp.close()
        response = client.get(
            f"/v1/requests/{request_id}",
            headers={"X-User-Id": "user-live"},
        )
        assert response.status_code == 200
        record = storage.get_request(redis, request_id)
        assert record is not None
        return response, record


def _assert_no_dlp_details(response: Any, records: dict[str, Any], caplog_text: str) -> None:
    response_text = response.text
    record_text = json.dumps(records, ensure_ascii=False)
    combined = "\n".join((response_text, record_text, caplog_text))
    assert TEXT not in response_text
    assert "SYNTHETIC-LIVE-TEXT-CANARY-251" not in response_text
    assert "SYNTHETIC-LIVE-TEXT-CANARY-251" not in caplog_text
    assert "+7 900 000-00-00" not in response_text
    assert "+7 900 000-00-00" not in caplog_text
    assert "PROCESSING_ERROR" not in combined
    assert "Unable to process text" not in combined
    assert "DLP detectors are unavailable" not in combined
    assert "Traceback (most recent call last)" not in combined


@pytest.mark.parametrize("scenario", STUB_SCENARIOS, ids=lambda item: item.name)
def test_stub_modes_over_http(
    scenario: StubScenario,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    with _stub_server(monkeypatch, scenario) as base_url:
        response, record = _run_operation(
            _settings(base_url, STUB_TOKEN, deadline_s=scenario.deadline_s)
        )

    _assert_no_dlp_details(response, record, caplog.text)
    assert "Traceback (most recent call last)" not in caplog.text

    if scenario.expectation == "ready":
        assert record["status"] == "pending"
        assert record["stage"] == "ready_for_model"
        assert response.json()["status"] == "pending"
        assert record["dlp_expires_at"]
        if scenario.mode == "mask":
            assert "+7 900 000-00-00" not in record["text"]
            assert "<PHONE_1>" in record["text"]
        else:
            assert record["text"] == TEXT
        return

    assert record["stage"] is None
    assert record["stage"] != "ready_for_model"

    if scenario.expectation == "blocked":
        assert record["status"] == "blocked"
        assert record["reason_code"] == "DLP_POLICY"
        assert response.json()["status"] == "blocked"
        assert response.json()["reason_code"] == "DLP_POLICY"
        return

    assert record["status"] == "failed"
    assert record["error"] == {
        "code": scenario.code,
        "message": FAILED_MESSAGE,
    }
    assert response.json()["status"] == "failed"
    assert response.json()["error"] == record["error"]
    assert record["text"] == ""


@external_configured
def test_configured_dlp_allows_or_masks() -> None:
    settings = Settings.from_env()
    response, record = _run_operation(settings)

    assert record["status"] == "pending"
    assert record["stage"] == "ready_for_model"
    assert response.json()["status"] == "pending"
    assert record["dlp_expires_at"]


@external_configured
def test_configured_dlp_wrong_token_is_unavailable(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    settings = Settings.from_env().model_copy(update={"dlp_token": "synthetic-invalid-token"})
    response, record = _run_operation(settings)

    _assert_no_dlp_details(response, record, caplog.text)
    assert record["status"] == "failed"
    assert record["stage"] is None
    assert record["error"] == {
        "code": "DLP_UNAVAILABLE",
        "message": FAILED_MESSAGE,
    }
    assert response.json()["error"] == record["error"]
    assert "DLP HTTP" not in response.text
