from __future__ import annotations

import asyncio
import io
import json
import logging
import time
import unittest
import uuid

from fastapi.testclient import TestClient

from app.core.config import RouterSettings
from app.core.safe_logging import ALLOWED_LOG_FIELDS, SafeJsonFormatter
from app.infrastructure.dlp_stub import StubDlpClient
from app.infrastructure.mock_provider import MockProviderAdapter
from app.main import create_app
from app.workers.main import serve
from tests.support import make_container

TOKEN = "SYNTHETIC-K1-TEST-TOKEN"
ACTOR_A = "user-alice"
ACTOR_B = "user-bob"


def _headers(actor: str = ACTOR_A) -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}", "X-Actor-Id": actor, "Content-Type": "application/json"}


def _uid() -> str:
    return str(uuid.uuid4())


class TestApiEndToEndM2(unittest.TestCase):
    def setUp(self) -> None:
        self.log_stream = io.StringIO()
        self.logger = logging.getLogger(f"test.e2e.{self.id()}")
        self.logger.handlers.clear()
        self.logger.propagate = False
        self.logger.setLevel(logging.INFO)
        handler = logging.StreamHandler(self.log_stream)
        handler.setFormatter(SafeJsonFormatter())
        self.logger.addHandler(handler)

        self.dlp = StubDlpClient()
        self.mock = MockProviderAdapter(logger=self.logger)
        self.container = make_container(
            settings=RouterSettings(k1_service_token=TOKEN, max_pending_jobs=5),
            dlp_client=self.dlp,
            provider_adapter=self.mock,
            logger=self.logger,
        )
        self.app = create_app(self.container)
        self.client = TestClient(self.app)
        self.client.__enter__()

    def tearDown(self) -> None:
        self.client.__exit__(None, None, None)

    def _drain(self) -> None:
        asyncio.run(self.container.build_worker().drain())

    def test_health_ready_and_models_catalog(self) -> None:
        self.assertEqual(self.client.get("/health/live").json(), {"status": "ok"})
        self.assertEqual(self.client.get("/health/ready").status_code, 200)

        self.dlp.set_ready(False)
        self.assertEqual(self.client.get("/health/ready").status_code, 503)
        self.dlp.set_ready(True)

        models = {m["model_id"]: m for m in self.client.get("/v1/models", headers=_headers()).json()["models"]}
        self.assertTrue(models["demo-model"]["available"])
        self.assertFalse(models["offline-model"]["available"])

    def test_full_m2_flow_repeat_conflict_ownership_expiry_and_safe_logs(self) -> None:
        rid = _uid()
        phone = "+7 999 888-77-66"
        email = "demo.secret@example.invalid"
        payload = {
            "request_id": rid,
            "chat_id": "chat-m2",
            "text": f"Контакт: {phone}, {email}",
            "model_preference": {"mode": "required", "model_id": "demo-model"},
            "allowed_model_ids": ["demo-model"],
        }

        r_post = self.client.post("/v1/requests", json=payload, headers=_headers())
        self.assertEqual(r_post.status_code, 202)
        self.assertEqual(r_post.headers.get("cache-control"), "no-store")
        self.assertEqual(self.client.get(f"/v1/requests/{rid}", headers=_headers()).json()["status"], "pending")

        self._drain()

        r_done = self.client.get(f"/v1/requests/{rid}", headers=_headers())
        self.assertEqual(r_done.status_code, 200)
        self.assertEqual(r_done.headers.get("cache-control"), "no-store")
        body = r_done.json()
        self.assertEqual(body["status"], "done")
        self.assertIn("<PHONE_1>", body["answer"])
        self.assertIn("<EMAIL_1>", body["answer"])
        self.assertNotIn(phone, body["answer"])
        self.assertNotIn(email, body["answer"])
        self.assertEqual(self.mock.total_calls, 1)

        # Exact repeat (including omitted default fields) -> 200 without 2nd model call
        r_rep = self.client.post("/v1/requests", json=dict(payload, context=[], attachments=[]), headers=_headers())
        self.assertEqual(r_rep.status_code, 200)
        self.assertEqual(r_rep.json(), body)
        self.assertEqual(self.mock.total_calls, 1)

        # Conflict -> 409; other user -> 404; expired result -> 410
        self.assertEqual(
            self.client.post("/v1/requests", json=dict(payload, text="Другой"), headers=_headers()).status_code,
            409,
        )
        self.assertEqual(self.client.get(f"/v1/requests/{rid}", headers=_headers(ACTOR_B)).status_code, 404)
        self.assertEqual(self.client.post("/v1/requests", json=payload, headers=_headers(ACTOR_B)).status_code, 404)

        self.container.store.drop_answer(rid)
        self.assertEqual(self.client.get(f"/v1/requests/{rid}", headers=_headers()).status_code, 410)
        self.assertEqual(self.client.post("/v1/requests", json=payload, headers=_headers()).status_code, 410)

        raw_logs = self.log_stream.getvalue()
        for secret in (phone, email, TOKEN, body["answer"]):
            self.assertNotIn(secret, raw_logs)
        for line in raw_logs.strip().splitlines():
            self.assertTrue(set(json.loads(line)).issubset(ALLOWED_LOG_FIELDS))

    def test_other_model_block_and_dlp_failure_never_call_model(self) -> None:
        other_id, blk_id, fail_id = _uid(), _uid(), _uid()
        self.dlp.set_request_mode(fail_id, "unavailable")

        self.client.post(
            "/v1/requests",
            json={
                "request_id": other_id,
                "chat_id": "c1",
                "text": "Привет",
                "model_preference": {"mode": "required", "model_id": "backup-model"},
                "allowed_model_ids": ["demo-model", "backup-model"],
            },
            headers=_headers(),
        )
        self.client.post(
            "/v1/requests",
            json={"request_id": blk_id, "chat_id": "c1", "text": "BLOCK_POLICY_TRIGGER", "allowed_model_ids": ["demo-model"]},
            headers=_headers(),
        )
        self.client.post(
            "/v1/requests",
            json={"request_id": fail_id, "chat_id": "c1", "text": "Привет", "allowed_model_ids": ["demo-model"]},
            headers=_headers(),
        )
        self._drain()

        self.assertEqual(self.client.get(f"/v1/requests/{other_id}", headers=_headers()).json()["error"]["code"], "MODEL_UNAVAILABLE")
        self.assertEqual(self.client.get(f"/v1/requests/{blk_id}", headers=_headers()).json()["reason_code"], "DLP_POLICY")
        self.assertEqual(self.client.get(f"/v1/requests/{fail_id}", headers=_headers()).json()["error"]["code"], "DLP_UNAVAILABLE")
        self.assertEqual(self.mock.total_calls, 0)

    def test_http_errors_limits_and_dedup_priority(self) -> None:
        canary = "RAW-CANARY-8822"
        self.assertEqual(self.client.get("/v1/models").status_code, 401)
        self.assertEqual(self.client.get("/v1/models", headers={"Authorization": f"Bearer {TOKEN}"}).status_code, 401)
        self.assertEqual(self.client.post("/v1/requests", content=b"{bad", headers=_headers()).status_code, 400)

        r422 = self.client.post(
            "/v1/requests",
            json={
                "request_id": _uid(),
                "chat_id": "c1",
                "text": canary,
                "context": [{"role": "system", "content": canary}],
                "allowed_model_ids": ["demo-model"],
            },
            headers=_headers(),
        )
        self.assertEqual(r422.status_code, 422)
        self.assertNotIn(canary, r422.text)

        self.assertEqual(
            self.client.post(
                "/v1/requests",
                json={"request_id": _uid(), "chat_id": "c1", "text": "hi", "allowed_model_ids": []},
                headers=_headers(),
            ).status_code,
            422,
        )
        self.assertEqual(
            self.client.post(
                "/v1/requests",
                json={"request_id": _uid(), "chat_id": "c1", "text": "a" * (65 * 1024), "allowed_model_ids": ["demo-model"]},
                headers=_headers(),
            ).status_code,
            413,
        )

        # Fill queue (5) -> repeat still returns 200, new returns 429
        first = {"request_id": _uid(), "chat_id": "c-q", "text": "first", "allowed_model_ids": ["demo-model"]}
        self.assertEqual(self.client.post("/v1/requests", json=first, headers=_headers()).status_code, 202)
        for _ in range(4):
            self.assertEqual(
                self.client.post(
                    "/v1/requests",
                    json={"request_id": _uid(), "chat_id": "c-q", "text": "hi", "allowed_model_ids": ["demo-model"]},
                    headers=_headers(),
                ).status_code,
                202,
            )
        self.assertEqual(self.client.post("/v1/requests", json=first, headers=_headers()).status_code, 200)
        self.assertEqual(
            self.client.post(
                "/v1/requests",
                json={"request_id": _uid(), "chat_id": "c-q", "text": "overflow", "allowed_model_ids": ["demo-model"]},
                headers=_headers(),
            ).status_code,
            429,
        )

        # DLP down -> repeat still 200, new returns 503
        self._drain()
        self.dlp.set_ready(False)
        self.assertEqual(self.client.post("/v1/requests", json=first, headers=_headers()).status_code, 200)
        self.assertEqual(
            self.client.post(
                "/v1/requests",
                json={"request_id": _uid(), "chat_id": "c-down", "text": "hi", "allowed_model_ids": ["demo-model"]},
                headers=_headers(),
            ).status_code,
            503,
        )
        self.dlp.set_ready(True)

    def test_worker_process_takes_job_and_stops_on_signal(self) -> None:
        rid = _uid()
        payload = {"request_id": rid, "chat_id": "c-bg", "text": "Привет", "allowed_model_ids": ["demo-model"]}
        self.assertEqual(self.client.post("/v1/requests", json=payload, headers=_headers()).status_code, 202)

        async def run_worker() -> None:
            stop = asyncio.Event()
            process = asyncio.create_task(serve(self.container, stop))
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                view = await self.container.store.lookup(request_id=rid, actor_id=ACTOR_A)
                if view.status == "terminal":
                    break
                await asyncio.sleep(0.01)
            stop.set()
            await asyncio.wait_for(process, timeout=5.0)

        asyncio.run(run_worker())
        self.assertEqual(self.client.get(f"/v1/requests/{rid}", headers=_headers()).json()["status"], "done")
