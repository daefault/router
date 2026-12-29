"""Общий live-набор клиента DLP по K2 1.0.0.

Адрес и токен для подключения к выбранной DLP берутся только из настроек
(DLP_BASE_URL, DLP_TOKEN). Тот же путь клиента прогоняется по HTTP-заглушке
во всех её режимах и с подменой ответа на block.

В тестах только синтетические данные. Настоящий провайдер не вызывается.
"""

from __future__ import annotations

import asyncio
import io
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

from app.core.config import RouterSettings
from app.core.safe_logging import SafeJsonFormatter
from app.infrastructure.dlp.http_client import HttpDlpClient
from app.infrastructure.mock_provider import MockProviderAdapter
from app.main import create_app
from dlp_stub.config import StubSettings
from dlp_stub.main import create_app as create_stub_app
from dlp_stub.store import TaskStore
from tests.support import headers, make_container, make_settings

DLP_URL_ENV = "DLP_BASE_URL"
DLP_TOKEN_ENV = "DLP_TOKEN"
STUB_TOKEN = "synthetic-live-dlp-token"
TEXT = "Позвони по номеру +7 900 000-00-00 SYNTHETIC-LIVE-TEXT-CANARY-251"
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
    StubScenario("allow_immediate", "allow", 0.0, "done"),
    StubScenario("allow_polled", "allow", 0.03, "done"),
    StubScenario("mask", "mask", 0.03, "done"),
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


def _settings(base_url: str, token: str, deadline_s: float = 20.0) -> RouterSettings:
    return make_settings(
        dlp_base_url=base_url,
        dlp_token=token,
        dlp_verify=False,
        dlp_deadline_seconds=deadline_s,
        dlp_poll_start_seconds=0.005,
        dlp_poll_max_seconds=0.01,
        dlp_poll_jitter=0.0,
        dlp_http_timeout_seconds=1.0,
    )


@dataclass(frozen=True)
class Operation:
    response: Any
    model: MockProviderAdapter
    logs: str


def _run_operation(settings: RouterSettings, *, text: str = TEXT) -> Operation:
    """Запрос через API, настоящий клиент DLP по HTTP, вызов заглушки модели и GET."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(SafeJsonFormatter())
    logger = logging.getLogger(f"test.live.{uuid.uuid4()}")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    model = MockProviderAdapter(logger=logger)
    container = make_container(
        settings=settings,
        dlp_client=HttpDlpClient.from_settings(settings),
        provider_adapter=model,
        logger=logger,
    )
    # Готовность DLP проверяет приём; здесь нужен исход самой проверки.
    container.dlp_client.is_ready = _always_ready  # type: ignore[method-assign]
    request_id = str(uuid.uuid4())
    payload = {
        "request_id": request_id,
        "chat_id": "chat-live",
        "text": text,
        "allowed_model_ids": ["demo-model"],
    }
    with TestClient(create_app(container)) as client:
        assert client.post("/v1/requests", json=payload, headers=headers()).status_code == 202
        asyncio.run(container.build_worker().drain())
        response = client.get(f"/v1/requests/{request_id}", headers=headers())
    assert response.status_code == 200
    return Operation(response, model, stream.getvalue())


async def _always_ready() -> bool:
    return True


def _assert_no_dlp_details(operation: Operation, caplog_text: str) -> None:
    combined = "\n".join((operation.response.text, operation.logs, caplog_text))
    for secret in (
        TEXT,
        "SYNTHETIC-LIVE-TEXT-CANARY-251",
        "+7 900 000-00-00",
        "PROCESSING_ERROR",
        "Unable to process text",
        "DLP detectors are unavailable",
        "DLP HTTP",
        "Traceback (most recent call last)",
    ):
        assert secret not in combined


@pytest.mark.parametrize("scenario", STUB_SCENARIOS, ids=lambda item: item.name)
def test_stub_modes_over_http(
    scenario: StubScenario,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    with _stub_server(monkeypatch, scenario) as base_url:
        operation = _run_operation(_settings(base_url, STUB_TOKEN, deadline_s=scenario.deadline_s))

    _assert_no_dlp_details(operation, caplog.text)
    body = operation.response.json()
    assert body["status"] == scenario.expectation
    if scenario.expectation == "done":
        assert operation.model.total_calls == 1
        sent = operation.model.last_requests[0].messages[0].content
        if scenario.mode == "mask":
            assert "+7 900 000-00-00" not in sent
            assert "<PHONE_1>" in sent
        else:
            assert sent == TEXT
        return
    assert operation.model.total_calls == 0
    if scenario.expectation == "blocked":
        assert body["reason_code"] == "DLP_POLICY"
    else:
        assert body["error"]["code"] == scenario.code


@external_configured
def test_configured_dlp_allows_or_masks() -> None:
    operation = _run_operation(make_settings())
    assert operation.response.json()["status"] == "done"
    assert operation.model.total_calls == 1


@external_configured
def test_configured_dlp_wrong_token_is_unavailable(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    operation = _run_operation(make_settings(dlp_token="synthetic-invalid-token"))
    _assert_no_dlp_details(operation, caplog.text)
    assert operation.response.json()["status"] == "failed"
    assert operation.response.json()["error"]["code"] == "DLP_UNAVAILABLE"
    assert operation.model.total_calls == 0


def test_ready_follows_dlp_health(monkeypatch: pytest.MonkeyPatch) -> None:
    available = StubScenario("ready", "mask", 0.0, "done")
    broken = StubScenario("not_ready", "unavailable", 0.0, "failed")
    for scenario, expected in ((available, True), (broken, False)):
        with _stub_server(monkeypatch, scenario) as base_url:
            dlp = HttpDlpClient.from_settings(_settings(base_url, STUB_TOKEN))
            assert asyncio.run(dlp.is_ready()) is expected
