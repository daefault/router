"""Полный контекст Router: история и файлы одним пакетом DLP."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
import unittest
import uuid

from fastapi.testclient import TestClient

from app.core.config import RouterSettings
from app.domain.models import DlpCheckResult, DlpFragment, DlpIncident
from app.infrastructure.dlp_stub import StubDlpClient
from app.infrastructure.mock_provider import MockProviderAdapter
from app.main import build_router_container, create_app
from app.worker.dlp_context import CheckedContext
from app.worker.dlp_package import PackageLimitError, build_package

TOKEN = "SYNTHETIC-K1-TEST-TOKEN"
HEADERS = {
    "Authorization": f"Bearer {TOKEN}",
    "X-Actor-Id": "user-context",
    "Content-Type": "application/json",
}


class RecordingDlp(StubDlpClient):
    def __init__(self) -> None:
        super().__init__()
        self.packages: list[tuple[DlpFragment, ...]] = []

    async def check_batch(
        self, request_id: str, fragments: Any, timeout_seconds: float
    ) -> DlpCheckResult:
        self.packages.append(tuple(fragments))
        return await super().check_batch(request_id, fragments, timeout_seconds)


class PartialDlp:
    """Отдаёт не все фрагменты: проверка Router обязана это отклонить."""

    def __init__(self) -> None:
        self.calls = 0

    async def is_ready(self) -> bool:
        return True

    async def check_batch(
        self, request_id: str, fragments: Any, timeout_seconds: float
    ) -> DlpCheckResult:
        del timeout_seconds
        self.calls += 1
        first = fragments[0] if fragments else DlpFragment(id="h0", text="")
        return DlpCheckResult(
            request_id=request_id,
            status="done",
            verdict="mask",
            fragments=(DlpFragment(id=first.id, text="<PHONE_1>"),),
            incident=DlpIncident(True, {"phone": 1}),
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
            asynchronous=True,
        )


class FullContextTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dlp = RecordingDlp()
        self.mock = MockProviderAdapter()
        self.container = build_router_container(
            settings=RouterSettings(k1_service_token=TOKEN, max_pending_jobs=20),
            dlp_client=self.dlp,
            provider_adapter=self.mock,
        )
        self.app = create_app(container=self.container, run_background_worker=False)
        self.client = TestClient(self.app)
        self.client.__enter__()

    def tearDown(self) -> None:
        self.client.__exit__(None, None, None)

    def _drain(self) -> None:
        asyncio.run(self.container.worker.drain())

    def _payload(self, **overrides: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "request_id": str(uuid.uuid4()),
            "chat_id": "chat-context",
            "text": "Сделай тон деловым",
            "context": [],
            "attachments": [],
            "allowed_model_ids": ["demo-model"],
        }
        payload.update(overrides)
        return payload

    def _post(self, payload: dict[str, Any]) -> Any:
        return self.client.post("/v1/requests", json=payload, headers=HEADERS)

    def _get(self, request_id: str, actor: str = "user-context") -> Any:
        headers = dict(HEADERS)
        headers["X-Actor-Id"] = actor
        return self.client.get(f"/v1/requests/{request_id}", headers=headers)

    def test_k6_secret_in_history_and_file_is_masked_for_model(self) -> None:
        phone = "+7 900 000-00-00"
        email = "ivan@example.invalid"
        payload = self._payload(
            context=[{"role": "user", "content": f"Мой телефон {phone}"}],
            attachments=[{"attachment_id": "att-1", "text": f"Почта {email}"}],
        )
        self.assertEqual(self._post(payload).status_code, 202)
        self._drain()

        body = self._get(payload["request_id"]).json()
        self.assertEqual(body["status"], "done")
        self.assertEqual(self.mock.total_calls, 1)
        request = self.mock.last_requests[0]
        all_text = "\n".join(message.content for message in request.messages)
        self.assertIn("<PHONE_1>", all_text)
        self.assertIn("<EMAIL_1>", all_text)
        self.assertNotIn(phone, all_text)
        self.assertNotIn(email, all_text)
        self.assertNotIn(phone, body["answer"])
        self.assertNotIn(email, body["answer"])
        self.assertEqual([message.role for message in request.messages], ["user", "user", "user"])

    def test_checked_messages_order_history_files_new(self) -> None:
        payload = self._payload(
            context=[
                {"role": "user", "content": "История пользователя"},
                {"role": "assistant", "content": "История ассистента"},
            ],
            attachments=[{"attachment_id": "att-1", "text": "Текст файла"}],
            text="Новое сообщение",
        )
        self.assertEqual(self._post(payload).status_code, 202)
        self._drain()
        self.assertEqual(self._get(payload["request_id"]).json()["status"], "done")

        request = self.mock.last_requests[0]
        self.assertEqual(
            [(message.role, message.content) for message in request.messages],
            [
                ("user", "История пользователя"),
                ("assistant", "История ассистента"),
                ("user", "Текст файла"),
                ("user", "Новое сообщение"),
            ],
        )

    def test_each_turn_checks_context_again(self) -> None:
        text = "Позвони +7 900 000-00-00"
        first = self._payload(text=text)
        second = self._payload(text=text)
        self.assertEqual(self._post(first).status_code, 202)
        self._drain()
        self.assertEqual(self._get(first["request_id"]).json()["status"], "done")

        self.dlp.set_request_mode(second["request_id"], "block")
        self.assertEqual(self._post(second).status_code, 202)
        self._drain()
        self.assertEqual(self._get(second["request_id"]).json()["status"], "blocked")
        self.assertEqual(self.dlp.total_checks, 2)
        self.assertEqual(self.mock.total_calls, 1)

    def test_partial_mask_keeps_unmasked_fragment(self) -> None:
        payload = self._payload(
            context=[{"role": "user", "content": "Позвони +7 900 000-00-00"}],
            text="Обычный текст",
        )
        self.assertEqual(self._post(payload).status_code, 202)
        self._drain()
        self.assertEqual(self._get(payload["request_id"]).json()["status"], "done")

        request = self.mock.last_requests[0]
        self.assertEqual(
            [message.content for message in request.messages],
            ["Позвони <PHONE_1>", "Обычный текст"],
        )

    def test_lost_fragment_is_invalid_response_and_never_calls_model(self) -> None:
        dlp = PartialDlp()
        mock = MockProviderAdapter()
        container = build_router_container(
            settings=RouterSettings(k1_service_token=TOKEN),
            dlp_client=dlp,
            provider_adapter=mock,
        )
        app = create_app(container=container, run_background_worker=False)
        with TestClient(app) as client:
            payload = self._payload(
                context=[{"role": "user", "content": "Позвони +7 900 000-00-00"}]
            )
            self.assertEqual(client.post("/v1/requests", json=payload, headers=HEADERS).status_code, 202)
            asyncio.run(container.worker.drain())
            body = client.get(f"/v1/requests/{payload['request_id']}", headers=HEADERS).json()
        self.assertEqual(body["status"], "failed")
        self.assertEqual(body["error"]["code"], "DLP_INVALID_RESPONSE")
        self.assertEqual(dlp.calls, 1)
        self.assertEqual(mock.total_calls, 0)

    def test_full_package_of_25_fragments_reaches_model(self) -> None:
        context = [
            {"role": "user" if index % 2 == 0 else "assistant", "content": f"История {index}"}
            for index in range(20)
        ]
        attachments = [
            {"attachment_id": f"att-{index}", "text": f"Файл {index}"} for index in range(4)
        ]
        payload = self._payload(
            context=context,
            attachments=attachments,
            text="Итоговое сообщение",
        )
        self.assertEqual(self._post(payload).status_code, 202)
        self._drain()
        self.assertEqual(self._get(payload["request_id"]).json()["status"], "done")

        self.assertEqual(len(self.dlp.packages), 1)
        self.assertEqual(len(self.dlp.packages[0]), 25)
        self.assertEqual(
            [item.id for item in self.dlp.packages[0]],
            [f"h{index}" for index in range(20)]
            + [f"f{index}" for index in range(4)]
            + ["m"],
        )
        self.assertEqual(self.mock.total_calls, 1)
        self.assertEqual(len(self.mock.last_requests[0].messages), 25)
        roles = [message.role for message in self.mock.last_requests[0].messages]
        self.assertEqual(roles[:20], ["user", "assistant"] * 10)
        self.assertEqual(roles[20:], ["user", "user", "user", "user", "user"])

    def test_active_intake_accepts_64_kib_and_rejects_one_more_byte(self) -> None:
        accepted = self._payload(text="a" * (64 * 1024))
        self.assertEqual(self._post(accepted).status_code, 202)
        rejected = self._payload(text="a" * (64 * 1024 + 1))
        response = self._post(rejected)
        self.assertEqual(response.status_code, 413)
        self.assertEqual(response.json()["error"]["code"], "PAYLOAD_TOO_LARGE")

    def test_package_builder_skips_empty_and_enforces_limits(self) -> None:
        record = {
            "request_id": "req-1",
            "text": "",
            "context": [
                {"role": "assistant", "content": ""},
                {"role": "assistant", "content": "Ответ"},
            ],
            "attachments": [
                {"attachment_id": "att-1", "text": ""},
                {"attachment_id": "att-2", "text": "Файл"},
            ],
        }
        package = build_package(record)
        self.assertEqual(
            [(item.id, item.text) for item in package.fragments],
            [("h0", "Ответ"), ("f0", "Файл")],
        )
        self.assertEqual([(part.role, part.source) for part in package.parts], [
            ("assistant", "history"),
            ("user", "attachment"),
        ])
        self.assertNotIn("role", package.as_payload()["fragments"][0])

        with self.assertRaises(PackageLimitError):
            build_package(
                {
                    "request_id": "req-2",
                    "text": "",
                    "context": [{"role": "user", "content": "x"} for _ in range(26)],
                    "attachments": [],
                }
            )
        with self.assertRaises(PackageLimitError):
            build_package({"request_id": "req-3", "text": "x" * (64 * 1024 + 1)})

    def test_checked_context_cannot_be_created_directly(self) -> None:
        with self.assertRaises(TypeError):
            CheckedContext(messages=())


if __name__ == "__main__":
    unittest.main()
