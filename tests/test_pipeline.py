"""Обработка задачи: пакет DLP, исходы проверки и сроки. Вызовы модели считаем в каждом случае."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import timedelta

import pytest

from app.container import RouterContainer
from app.domain.dlp_package import build_package
from app.domain.models import (
    Attachment,
    CheckedRequest,
    Completion,
    DlpCheckResult,
    DlpFragment,
    DlpIncident,
    Message,
    RouterJob,
    TerminalResult,
)
from app.infrastructure.mock_provider import MockProviderAdapter
from tests.support import Clock, make_container

REQUEST_ID = "81823796-ec17-4911-a66e-062ac0a378b2"
JOB = RouterJob(
    request_id=REQUEST_ID,
    chat_id="chat-1",
    actor_id="user-1",
    text="Позвони +7 900 000-00-00",
    allowed_model_ids=("demo-model",),
    context=(Message("user", "Старое сообщение"),),
    attachments=(Attachment("att-1", "Текст файла"),),
)


class FakeDlp:
    """Отдаёт заданный вердикт и при необходимости сдвигает часы, будто проверка шла долго."""

    def __init__(self, clock: Clock, verdict: str = "allow", *, error: str | None = None) -> None:
        self.clock = clock
        self.verdict = verdict
        self.error = error
        self.takes_seconds = 0.0
        self.timeouts: list[float] = []

    async def is_ready(self) -> bool:
        return True

    async def aclose(self) -> None:
        return None

    async def check_batch(
        self, request_id: str, fragments: Sequence[DlpFragment], timeout_seconds: float
    ) -> DlpCheckResult:
        self.timeouts.append(timeout_seconds)
        self.clock.advance(self.takes_seconds)
        if self.error is not None:
            return DlpCheckResult(request_id, "failed", error_code=self.error)
        checked = tuple(fragments)
        if self.verdict == "mask":
            checked = tuple(
                DlpFragment(item.id, item.text.replace("+7 900 000-00-00", "<PHONE_1>"))
                for item in fragments
            )
        return DlpCheckResult(
            request_id,
            "done",
            self.verdict,  # type: ignore[arg-type]
            () if self.verdict == "block" else checked,
            DlpIncident(False) if self.verdict == "allow" else DlpIncident(True, {"phone": 1}),
            self.clock() + timedelta(minutes=30),
            True,
        )


class Setup:
    def __init__(
        self, *, dlp_verdict: str = "allow", dlp_error: str | None = None, **parts: object
    ) -> None:
        self.clock = Clock()
        self.dlp = FakeDlp(self.clock, dlp_verdict, error=dlp_error)
        self.model = parts.pop("model", None) or MockProviderAdapter()
        self.container: RouterContainer = make_container(
            dlp_client=self.dlp,
            provider_adapter=self.model,  # type: ignore[arg-type]
            clock=self.clock,
        )

    def run(self, *, waited_seconds: float = 0.0) -> TerminalResult:
        async def scenario() -> TerminalResult:
            await self.container.processor.refresh_catalog()
            await self.container.store.submit(JOB, "fingerprint")
            self.clock.advance(waited_seconds)
            await self.container.build_worker().drain()
            view = await self.container.store.lookup(request_id=REQUEST_ID, actor_id="user-1")
            assert view.result is not None
            return view.result

        return asyncio.run(scenario())


def test_package_includes_history_files_and_new_message() -> None:
    package = build_package(
        {
            "request_id": REQUEST_ID,
            "text": JOB.text,
            "context": [{"role": "user", "content": "Старое сообщение"}],
            "attachments": [{"attachment_id": "att-1", "text": "Текст файла"}],
        }
    )
    assert package.request_id == REQUEST_ID
    assert [(item.id, item.text) for item in package.fragments] == [
        ("h0", "Старое сообщение"),
        ("f0", "Текст файла"),
        ("m", "Позвони +7 900 000-00-00"),
    ]
    assert [(part.id, part.role, part.source) for part in package.parts] == [
        ("h0", "user", "history"),
        ("f0", "user", "attachment"),
        ("m", "user", "message"),
    ]
    assert package.as_payload()["fragments"] == [
        {"id": "h0", "text": "Старое сообщение"},
        {"id": "f0", "text": "Текст файла"},
        {"id": "m", "text": "Позвони +7 900 000-00-00"},
    ]


@pytest.mark.parametrize(
    ("verdict", "last_message"),
    [("mask", "Позвони <PHONE_1>"), ("allow", "Позвони +7 900 000-00-00")],
)
def test_checked_text_from_dlp_reaches_model(verdict: str, last_message: str) -> None:
    setup = Setup(dlp_verdict=verdict)
    assert setup.run().status == "done"
    assert setup.model.total_calls == 1
    assert [(m.role, m.content) for m in setup.model.last_requests[0].messages] == [
        ("user", "Старое сообщение"),
        ("user", "Текст файла"),
        ("user", last_message),
    ]


def test_block_finishes_with_dlp_policy() -> None:
    setup = Setup(dlp_verdict="block")
    result = setup.run()
    assert (result.status, result.reason_code) == ("blocked", "DLP_POLICY")
    assert setup.model.total_calls == 0


@pytest.mark.parametrize(
    "code",
    ["DLP_UNAVAILABLE", "DLP_INVALID_RESPONSE", "DLP_TIMEOUT", "DLP_EXPIRED"],
)
def test_dlp_failure_matrix_never_calls_model(code: str) -> None:
    setup = Setup(dlp_error=code)
    result = setup.run()
    assert (result.status, result.error_code) == ("failed", code)
    assert setup.model.total_calls == 0


@pytest.mark.parametrize("waited_seconds", [31, 181])
def test_queue_wait_over_timeout_finishes_failed_timeout(waited_seconds: float) -> None:
    setup = Setup()
    result = setup.run(waited_seconds=waited_seconds)
    assert (result.status, result.error_code) == ("failed", "TIMEOUT")
    assert setup.dlp.timeouts == []
    assert setup.model.total_calls == 0


def test_queue_wait_of_30_seconds_is_allowed() -> None:
    assert Setup().run(waited_seconds=30).status == "done"


@pytest.mark.parametrize("dlp_error", [None, "DLP_TIMEOUT"])
def test_operation_timeout_after_dlp_finishes_failed_timeout(dlp_error: str | None) -> None:
    setup = Setup(dlp_error=dlp_error)
    setup.dlp.takes_seconds = 180
    result = setup.run()
    assert (result.status, result.error_code) == ("failed", "TIMEOUT")
    assert setup.model.total_calls == 0


def test_adapter_that_breaks_contract_does_not_stop_worker() -> None:
    class BrokenAdapter(MockProviderAdapter):
        async def complete(self, request: CheckedRequest) -> Completion:
            return None  # type: ignore[return-value]

    result = Setup(model=BrokenAdapter()).run()
    assert (result.status, result.error_code) == ("failed", "PROVIDER_ERROR")
